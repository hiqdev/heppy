# -*- coding: utf-8 -*-

import json
import unittest
from heppy.Request import Request
from heppy.SmartRequest import SmartRequest, ERROR_KIND_KEY, CONNECTION_ERROR, DEADLINE_KEY

class TestSmartRequest(unittest.TestCase):
    def test_get_xml_from_xml(self):
        data = self.HELLO_DATA
        xml = str(Request.build(data))
        request = SmartRequest(xml)
        self.assertEqual(xml, request.get_query())

    def test_get_xml_from_dict(self):
        data = self.HELLO_DATA
        xml = str(Request.build(data))
        request = SmartRequest(data)
        self.assertEqual(xml, request.get_query())

    def test_get_xml_from_json(self):
        data = self.HELLO_DATA
        xml = str(Request.build(data))
        request = SmartRequest(json.dumps(data))
        self.assertEqual(xml, request.get_query())

    def test_perform_xml(self):
        data = self.HELLO_DATA
        xml = str(Request.build(data))
        reply = SmartRequest(xml).perform(self.make_response, self.relogin)
        self.assertEqual(self.make_response(xml), reply)

    def test_perform_dict(self):
        data = self.HELLO_DATA
        xml = str(Request.build(data))
        reply = SmartRequest(data).perform(self.make_response, self.relogin)
        self.assertEqual({'svID': 'test'}, reply)

    def test_perform_json(self):
        data = self.HELLO_DATA
        xml = str(Request.build(data))
        reply = SmartRequest(json.dumps(data)).perform(self.make_response, self.relogin)
        self.assertEqual('{"svID": "test"}', reply)

    def test_perform_xml_error(self):
        reply = SmartRequest('test').perform(self.raise_error, self.relogin)
        self.assertEqual(self.TEST_ERROR, reply)

    def test_perform_dict_error(self):
        data = self.HELLO_DATA
        reply = SmartRequest(data).perform(self.raise_error, self.relogin)
        self.assertEqual({'_error': self.TEST_ERROR}, reply)

    def test_perform_json_error(self):
        data = self.HELLO_DATA
        reply = SmartRequest(json.dumps(data)).perform(self.raise_error, self.relogin)
        self.assertEqual(json.dumps({'_error': self.TEST_ERROR}), reply)

    def test_perform_dict_connection_error_has_connection_kind(self):
        reply = SmartRequest(self.HELLO_DATA).perform(self.raise_connection_error, self.relogin)
        self.assertEqual({'_error': self.TEST_ERROR, ERROR_KIND_KEY: CONNECTION_ERROR}, reply)

    def test_perform_json_connection_error_has_connection_kind(self):
        reply = SmartRequest(json.dumps(self.HELLO_DATA)).perform(self.raise_connection_error, self.relogin)
        self.assertEqual(json.dumps({'_error': self.TEST_ERROR, ERROR_KIND_KEY: CONNECTION_ERROR}), reply)

    def test_perform_xml_connection_error_is_its_message(self):
        reply = SmartRequest('test').perform(self.raise_connection_error, self.relogin)
        self.assertEqual(self.TEST_ERROR, reply)

    def test_logs_authorization_error(self):
        query = '<epp><command><info><domain:info><domain:name>example.info</domain:name>' \
            '<domain:authInfo><domain:pw>secret</domain:pw></domain:authInfo></domain:info></info></command></epp>'
        reply_xml = self.AUTHORIZATION_ERROR
        with self.assertLogs(level='WARNING') as logs:
            reply = SmartRequest(query).perform(lambda q: reply_xml, self.relogin)
        self.assertEqual(reply_xml, reply)
        self.assertEqual(1, len(logs.output))
        log = logs.output[0]
        self.assertIn('EPP 2201 sv-2201: Authorization error / Unauthorized TLD', log)
        self.assertIn('example.info', log)
        self.assertIn('<domain:pw>***</domain:pw>', log)
        self.assertNotIn('secret', log)
        self.assertIn('<reason>Unauthorized TLD</reason>', log)

    def test_does_not_log_other_replies(self):
        with self.assertNoLogs(level='WARNING'):
            SmartRequest(self.HELLO_DATA).perform(self.make_response, self.relogin)

    def test_deadline_from_dict(self):
        request = SmartRequest(dict(self.HELLO_DATA, **{DEADLINE_KEY: 1764072000.5}))
        self.assertEqual(1764072000.5, request.get_deadline())

    def test_deadline_from_json(self):
        request = SmartRequest(json.dumps(dict(self.HELLO_DATA, **{DEADLINE_KEY: 1764072000.5})))
        self.assertEqual(1764072000.5, request.get_deadline())

    def test_no_deadline_when_not_given(self):
        self.assertIsNone(SmartRequest(self.HELLO_DATA).get_deadline())
        self.assertIsNone(SmartRequest(json.dumps(self.HELLO_DATA)).get_deadline())

    def test_no_deadline_in_xml(self):
        self.assertIsNone(SmartRequest(self.HELLO).get_deadline())

    def test_bad_deadline_is_ignored(self):
        self.assertIsNone(SmartRequest(dict(self.HELLO_DATA, **{DEADLINE_KEY: 'soon'})).get_deadline())
        self.assertIsNone(SmartRequest('{not json').get_deadline())

    def test_deadline_is_not_rendered(self):
        request = SmartRequest(dict(self.HELLO_DATA, **{DEADLINE_KEY: 1764072000.5}))
        self.assertEqual(self.HELLO, request.get_query())

    AUTHORIZATION_ERROR = '''<?xml version="1.0" encoding="UTF-8"?>
<epp xmlns="urn:ietf:params:xml:ns:epp-1.0">
    <response>
        <result code="2201">
            <msg>Authorization error</msg>
            <extValue>
                <value><text>x</text></value>
                <reason>Unauthorized TLD</reason>
            </extValue>
        </result>
        <trID>
            <svTRID>sv-2201</svTRID>
        </trID>
    </response>
</epp>'''

    HELLO_DATA = {'command':  'epp:hello'}

    HELLO = str(Request.build(HELLO_DATA))

    GREETING = '''<?xml version="1.0" ?>
<epp xmlns="urn:ietf:params:xml:ns:epp-1.0" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:schemaLocation="urn:ietf:params:xml:ns:epp-1.0 epp-1.0.xsd">
    <greeting>
        <svID>test</svID>
    </greeting>
</epp>'''

    def make_response(self, query):
        if query == self.HELLO:
            return self.GREETING
        return 'UNKNOWN QUERY'

    def relogin(self):
        pass

    TEST_ERROR = 'test error'

    def raise_error(self, query):
        raise Exception(self.TEST_ERROR)

    def raise_connection_error(self, query):
        raise TimeoutError(self.TEST_ERROR)

if __name__ == '__main__':
    unittest.main()
