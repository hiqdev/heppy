# -*- coding: utf-8 -*-

import io
import json
import sys
import time
import unittest
from datetime import timedelta
from unittest import mock
from heppy.Daemon import Daemon, EXIT_PLANNED, EXIT_SESSION_REJECTED, DEADLINE_MARGIN_SECONDS, RequestExpired
from heppy.SmartRequest import DEADLINE_KEY


class ConnectedClient:
    def is_connected(self):
        return True

    def disconnect(self):
        pass


class FakeClient:
    """Client that records calls; connected tells what is_connected() reports."""

    def __init__(self, connected):
        self.connected = connected
        self.disconnected = False

    def is_connected(self):
        return self.connected

    def disconnect(self):
        self.disconnected = True
        self.connected = False


def unexpected_request(query):
    raise AssertionError('no request expected, got %r' % query)


def closed_connection(query):
    raise ConnectionError('closed the connection without a reply, connection dropped')


class TestDaemon(unittest.TestCase):
    def make_daemon(self, hello_reply=None):
        daemon = Daemon({}, {})
        daemon.smart_request = lambda query: hello_reply
        return daemon

    def assert_exits_with(self, code, daemon):
        with self.assertRaises(SystemExit) as raised:
            daemon.recheck()
        self.assertEqual(code, raised.exception.code)

    def test_forcequit_exits_planned(self):
        daemon = self.make_daemon()
        daemon.started -= daemon.forcequitDelta + timedelta(seconds=1)
        self.assert_exits_with(EXIT_PLANNED, daemon)

    def test_signal_quit_exits_planned(self):
        daemon = self.make_daemon()
        with self.assertRaises(SystemExit) as raised:
            daemon.quit()
        self.assertEqual(EXIT_PLANNED, raised.exception.code)

    def test_forcequit_exits_planned_when_logout_finds_connection_closed(self):
        daemon = self.make_daemon()
        daemon.client = ConnectedClient()
        daemon.request = closed_connection
        daemon.started -= daemon.forcequitDelta + timedelta(seconds=1)
        self.assert_exits_with(EXIT_PLANNED, daemon)

    def test_forcequit_exits_planned_when_logout_times_out(self):
        daemon = self.make_daemon()
        daemon.client = FakeClient(connected=True)

        def timed_out(query):
            raise TimeoutError('EPP: no reply in 15.0s, connection dropped')

        daemon.request = timed_out
        daemon.started -= daemon.forcequitDelta + timedelta(seconds=1)
        self.assert_exits_with(EXIT_PLANNED, daemon)
        self.assertTrue(daemon.client.disconnected)

    def test_quit_logs_out_and_disconnects_a_live_session(self):
        daemon = self.make_daemon()
        daemon.client = FakeClient(connected=True)
        sent = []
        daemon.request = sent.append
        with self.assertRaises(SystemExit) as raised:
            daemon.quit()
        self.assertEqual(EXIT_PLANNED, raised.exception.code)
        self.assertEqual(1, len(sent))
        self.assertIn('logout', str(sent[0]))
        self.assertTrue(daemon.client.disconnected)

    def test_quit_on_dropped_connection_neither_reconnects_nor_logs_in(self):
        daemon = self.make_daemon()
        daemon.client = FakeClient(connected=False)
        daemon.request = unexpected_request
        daemon.reconnect = lambda: self.fail('quit must not reconnect')
        daemon.login = lambda args=None: self.fail('quit must not log in')
        with self.assertRaises(SystemExit) as raised:
            daemon.quit()
        self.assertEqual(EXIT_PLANNED, raised.exception.code)

    def test_cli_quit_with_args_exits_planned(self):
        daemon = self.make_daemon()
        with self.assertRaises(SystemExit) as raised:
            daemon.quit({'command': 'quit', 'path': 'epp.json'})
        self.assertEqual(EXIT_PLANNED, raised.exception.code)

    def test_quit_keeps_exit_code_when_stdout_is_closed(self):
        daemon = self.make_daemon()
        closed = io.StringIO()
        closed.close()
        with mock.patch.object(sys, 'stdout', closed):
            with self.assertRaises(SystemExit) as raised:
                daemon.quit(EXIT_SESSION_REJECTED)
        self.assertEqual(EXIT_SESSION_REJECTED, raised.exception.code)

    def test_rejected_hello_exits_session_rejected(self):
        daemon = self.make_daemon({'result_code': '2500'})
        daemon.force_hello = True
        self.assert_exits_with(EXIT_SESSION_REJECTED, daemon)

    def test_accepted_hello_keeps_running(self):
        daemon = self.make_daemon({'svID': 'test'})
        daemon.force_hello = True
        daemon.recheck()



class RecordingClient(ConnectedClient):
    """Answers every command with a hello greeting and keeps what was sent."""

    GREETING = '<?xml version="1.0" ?><epp xmlns="urn:ietf:params:xml:ns:epp-1.0"><greeting><svID>test</svID></greeting></epp>'

    def __init__(self, failures=None):
        self.sent = []
        self.failures = list(failures or [])

    def request(self, query):
        self.sent.append(query.decode('utf-8'))
        if self.failures:
            raise self.failures.pop(0)
        return self.GREETING


class TestDaemonDeadline(unittest.TestCase):
    """A command whose caller stopped waiting must not reach the registry."""

    HELLO = {'command': 'epp:hello'}
    POLL_REQ = {'command': 'epp:poll', 'op': 'req'}
    TRANSFER = {'command': 'domain:transfer', 'op': 'request', 'name': 'example.com', 'pw': 'secret'}

    def make_daemon(self, client):
        daemon = Daemon({}, {})
        daemon.client = client
        return daemon

    def with_deadline(self, data, seconds_left):
        return json.dumps(dict(data, **{DEADLINE_KEY: time.time() + seconds_left}))

    def test_request_in_time_is_sent(self):
        client = RecordingClient()
        reply = self.make_daemon(client).smart_request(self.with_deadline(self.HELLO, 15))

        self.assertEqual(1, len(client.sent))
        self.assertEqual({'svID': 'test'}, json.loads(reply))

    def test_request_without_deadline_is_sent(self):
        client = RecordingClient()
        self.make_daemon(client).smart_request(json.dumps(self.TRANSFER))

        self.assertEqual(1, len(client.sent))

    def test_expired_request_is_not_sent(self):
        client = RecordingClient()
        with mock.patch('heppy.Daemon.pprint'):
            reply = self.make_daemon(client).smart_request(self.with_deadline(self.TRANSFER, -3))

        self.assertEqual([], client.sent)
        self.assertIn('request expired', json.loads(reply)['_error'])

    def test_request_within_the_margin_is_not_sent(self):
        client = RecordingClient()
        with mock.patch('heppy.Daemon.pprint'):
            self.make_daemon(client).smart_request(self.with_deadline(self.TRANSFER, DEADLINE_MARGIN_SECONDS / 2))

        self.assertEqual([], client.sent)

    def test_expired_request_does_not_reconnect(self):
        daemon = self.make_daemon(None)
        daemon.reconnect = mock.Mock()
        with mock.patch('heppy.Daemon.pprint'):
            daemon.smart_request(self.with_deadline(self.TRANSFER, -3))

        daemon.reconnect.assert_not_called()

    def test_request_that_expires_during_the_reconnect_is_not_sent(self):
        client = RecordingClient()
        daemon = self.make_daemon(None)
        deadline = time.time() + 10

        def slow_reconnect():
            daemon.client = client
            clock.return_value = deadline

        daemon.reconnect = slow_reconnect
        with mock.patch('heppy.Daemon.time.time', return_value=deadline - 5) as clock, \
                mock.patch('heppy.Daemon.pprint'):
            daemon.smart_request(json.dumps(dict(self.TRANSFER, **{DEADLINE_KEY: deadline})))

        self.assertEqual([], client.sent)

    def test_read_retry_that_would_be_late_is_not_sent(self):
        client = RecordingClient([ConnectionError('closed the connection without a reply')])
        daemon = self.make_daemon(client)
        deadline = time.time() + 10

        def slow_reconnect():
            clock.return_value = deadline

        daemon.reconnect = slow_reconnect
        with mock.patch('heppy.Daemon.time.time', return_value=deadline - 5) as clock, \
                mock.patch('heppy.Daemon.pprint'):
            daemon.smart_request(json.dumps(dict(self.POLL_REQ, **{DEADLINE_KEY: deadline})))

        self.assertEqual(1, len(client.sent))

    def test_login_is_not_limited_by_a_deadline(self):
        client = RecordingClient()
        daemon = self.make_daemon(client)

        daemon.request('<epp/>')

        self.assertEqual(['<epp/>'], client.sent)

    def test_expired_request_raises_from_request(self):
        daemon = self.make_daemon(RecordingClient())
        with mock.patch('heppy.Daemon.pprint'), self.assertRaises(RequestExpired):
            daemon.request('<epp/>', time.time() - 1)

if __name__ == '__main__':
    unittest.main()
