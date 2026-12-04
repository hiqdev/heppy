# -*- coding: utf-8 -*-

import os
import time
import socket
from pprint import pprint
from datetime import datetime, timedelta

from heppy.EPP import REPP, is_read_only
from heppy.Error import Error
from heppy.Login import Login
from heppy.Logout import Logout
from heppy.Client import Client
from heppy.Request import Request
from heppy.Systemd import Systemd
from heppy.Response import Response
from heppy.RabbitMQ import RPCServer
from heppy.SmartRequest import SmartRequest
from heppy.SignalHandler import SignalHandler

QUIT_MESSAGE = 'Daemon is quitting...'
EXIT_PLANNED = 0
EXIT_SESSION_REJECTED = 1
# A command is not sent this close to its caller's deadline: the reply would
# come after the caller gave up. Also covers clock skew between the hosts.
DEADLINE_MARGIN_SECONDS = 1.0


class RequestExpired(Exception):
    """The caller stopped waiting before the command was sent, so it is not."""


class Daemon:
    def __init__(self, config, rabbit_config):
        self.config = config
        self.rabbit_config = rabbit_config
        self.is_external = False
        self.client = None
        self.handler = SignalHandler({
            'SIGINT':  self.quit,
            'SIGTERM': self.quit,
            'SIGHUP':  self.hello,
            'SIGUSR1': self.hello,
            'SIGUSR2': self.hello,
        })
        self.login_args = {}
        self.login_query = None
        self.logout_query = None
        self.force_quit = False
        self.force_hello = False
        self.started = datetime.now()
        self.last_command = datetime.now()
        self.last_hello = self.last_command
        self.refreshSeconds = timedelta(**config.get('refreshInterval', {'seconds': 30})).total_seconds()
        self.keepaliveDelta = timedelta(**config.get('keepaliveInterval', {'minutes': 5}))  # override via keepaliveInterval in epp.json
        self.forcequitDelta = timedelta(**config.get('forcequitInterval', {'hours': 23}))
        # hello is answered without a login too, so it can't tell a session
        # that lost its login. poll req needs one and changes nothing (only
        # ack dequeues). {} or zero disables the check.
        self.sessionCheckDelta = timedelta(**config.get('sessionCheckInterval', {'minutes': 5}))
        self.last_session_check = self.last_command

    def quit(self, code=EXIT_PLANNED):
        # bin/heppyd calls a command as method(args): `heppyd <config> quit`
        # passes its Args here, which SystemExit would print and exit with 1.
        if not isinstance(code, int):
            code = EXIT_PLANNED
        if self.is_connected():
            self.end_session()
        try:
            print(QUIT_MESSAGE, flush=True)
        except (OSError, ValueError):
            # stdout closed or its pipe gone: the quit must keep its exit code
            pass
        raise SystemExit(code)

    def end_session(self):
        try:
            self.logout()
        except OSError as e:
            pprint('LOGOUT FAILED: %s' % e)
        self.client.disconnect()

    def hello(self):
        pprint("HELLO")
        self.force_hello = True

    def start(self, args=None):
        args = {} if args is None else args
        # Copy: Login.build() fills objURIs/extURIs from the greeting in place,
        # and a reconnect must build them from the new greeting.
        self.login_args = dict(args)
        self.connect()
        self.login(args)
        self.consume()

    def consume(self):
        socket_config = self.config.get('SocketServer')
        if socket_config:
            from heppy.SocketServer import SocketServer
            self.server = SocketServer(socket_config['address'])
            self.server.consume(self.smart_request, self.recheck, self.refreshSeconds)
        else:
            self.server = RPCServer(self.rabbit_config)
            self.server.consume(self.smart_request, self.recheck, self.refreshSeconds)

    def recheck(self):
        if self.needs_quit():
            self.quit()
        if self.needs_hello():
            response = self.smart_request({'command': 'epp:hello'})
            code = response.get('result_code', None)
            if code in ['2002', '2200', '2500', '2501', '2502']:
                self.quit(EXIT_SESSION_REJECTED)
            self.last_hello = datetime.now()
        if self.needs_session_check():
            self.check_session()

    def basic_loop(self):
        while True:
            self.recheck()
            self.server.connection.add_timeout(self.refreshSeconds, self.stop_consuming)
            self.server.basic_consume(self.smart_request)

    def needs_quit(self):
        if self.force_quit:
            return True
        return datetime.now() > self.started + self.forcequitDelta

    def needs_hello(self):
        if self.force_hello:
            self.force_hello = False
            return True
        return datetime.now() > self.last_hello + self.keepaliveDelta

    def needs_session_check(self):
        if not self.sessionCheckDelta:
            return False
        return datetime.now() > self.last_session_check + self.sessionCheckDelta

    SESSION_OK_CODES = ['1300', '1301']

    def check_session(self):
        """poll req on the live session; if the registry refuses it (e.g. 2201
        on a connection that lost its login), reconnect and log in again.

        SmartRequest has already re-logged in on the session-error codes.
        A reply with no result code (connection lost, timeout) needs nothing
        here: the connection is dropped and the next request reconnects.
        """
        self.last_session_check = datetime.now()
        response = self.smart_request({'command': 'epp:poll', 'op': 'req'})
        code = response.get('result_code') if isinstance(response, dict) else None
        if code is None or code in self.SESSION_OK_CODES:
            return
        pprint('SESSION CHECK: poll req answered %s %s, reconnecting' % (code, response.get('result_msg', '')))
        try:
            self.reconnect()
        except Exception as e:
            # No client is left, so the next request reconnects again.
            pprint('SESSION CHECK: reconnect failed: %s' % e)

    def stop_consuming(self):
        self.server.channel.stop_consuming()

    def systemd(self, args=None):
        args = {} if args is None else args
        if 0 not in args:
            Error.die(3, 'no systemd command given')

        command = args.pop(0)
        config_path = self.config.abs_path
        bin_path = os.path.abspath(args['zcmd'])
        Systemd(
            name='heppy-' + self.config['name'],
            num=self.config['clientsNum'],
            exec_start=f"{bin_path} {config_path} start",
            work_dir=os.path.dirname(config_path)
        ).call(command, args)

    def connect(self):
        if self.client is not None:
            return
        if self.is_external:
            self.connect_external()
        else:
            self.connect_internal()

    def relogin(self):
        self.logout({})
        return self.login({})

    def login(self, args=None):
        if args is None:
            args = {}
        try:
            query = self.get_login_query(args)
            # stdout is the pod log: never print the registrar password
            pprint(Request.mask_passwords(Request.prettifyxml(query)))
            reply = self.request(query)
            pprint(Request.prettifyxml(reply))
        except Error:
            Error.die(2, 'failed to perform login request')
        error = None
        try:
            response = Response.parsexml(reply)
            data = response.data
            pprint(data)
        except Error as e:
            error = e.message
            data = e.data
        if error is not None and data['result_code'] != '2002':
            Error.die(2, 'bad login response', data)
        if data['result_code'] in ['2200', '2500', '2501', '2502']:
            Error.die(2, data.get('result_msg', data.get('msg')) if error is None else error, data)
        pprint('LOGIN OK')

    def get_login_query(self, args=None):
        if args is None:
            args = {}

        if self.login_query is None:
            greeting = self.client.get_greeting()
            greetobj = Response.parsexml(greeting)
            pprint(greetobj.data)
            request = Login.build(self.config, greeting, args)
            self.login_query = request.toxml()
        return self.login_query

    def connect_internal(self):
        config = self.config['epp']
        config['dir'] = self.config.get_dir()
        self.client = REPP(self.config['epp'])

    def logout(self, args=None):
        if self.logout_query is None:
            request = Logout.build()
            self.logout_query = request.toxml()
        query = self.logout_query
        self.request(query)

    def connect_external(self):
        try:
            self.client = Client(self.config['local']['address'])
            self.client.connect()
        except socket.error:
            os.system(self.config['zdir'] + '/eppyd ' + self.config.path + ' &')
            time.sleep(2)
            self.client = Client(self.config['local']['address'])

    def reconnect(self):
        pprint('RECONNECT: connection to registry was lost')
        self.client = None
        self.login_query = None
        self.connect()
        self.login(dict(self.login_args))

    def request(self, query, deadline=None) -> str:
        # A command whose caller has stopped waiting (deadline, unix time) is
        # not sent: e.g. one that waited in the queue behind a registry that
        # did not answer. Otherwise the registry could change data after the
        # caller reported the command failed. Login and logout have none.
        #
        # EPP drops a broken connection (timeout/SSL error, no reply) and the
        # next request reconnects and logs in, also after a reconnect that
        # failed and left no client. A lost connection (ConnectionError) is
        # retried once on a new, logged-in connection, but only for a command
        # that just reads: any other may already have been executed by the
        # registry, so it is reported, not sent again. A timeout is never
        # retried: the registry may still be working on the command.
        self.ensure_in_time(deadline)
        self.ensure_connected()
        try:
            return self.send_in_time(query, deadline)
        except ConnectionError as e:
            if not is_read_only(query):
                raise
            pprint('RETRY after lost connection (%s)' % e)
            self.reconnect()
            return self.send_in_time(query, deadline)

    def send_in_time(self, query, deadline) -> str:
        # A reconnect and login may have used up the time left.
        self.ensure_in_time(deadline)
        return self.send(query)

    @staticmethod
    def ensure_in_time(deadline):
        if deadline is None:
            return
        if time.time() >= deadline - DEADLINE_MARGIN_SECONDS:
            message = 'request expired before it was sent: its caller has stopped waiting for the reply'
            pprint('EXPIRED: %s' % message)
            raise RequestExpired(message)

    def ensure_connected(self):
        if not self.is_connected():
            self.reconnect()

    def is_connected(self):
        is_connected = getattr(self.client, 'is_connected', None)
        return self.client is not None and (is_connected is None or is_connected())

    def send(self, query) -> str:
        with self.handler.block_signals():
            self.last_command = datetime.now()
            reply = self.client.request(query if isinstance(query, bytes) else query.encode('utf-8'))
        return reply if isinstance(reply, str) else reply.decode('utf-8')

    def smart_request(self, query):
        request = SmartRequest(query)
        deadline = request.get_deadline()
        return request.perform(lambda xml: self.request(xml, deadline), self.relogin)
