import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, call, patch

import requests
import main

ROWS = [{'finance_nm': 'Test', 'account_nm': 'Value', 'a': '1'}]


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.legacy = root / 'last_month.txt'
        self.legacy.write_text('202606')
        self.state = root / 'monitor_state.json'
        for name, value in {'LAST_MONTH_FILE': self.legacy, 'STATE_FILE': self.state,
                            'API_KEY': 'fake', 'get_kst_now': Mock(return_value=datetime(2026, 12, 7, tzinfo=main.KST))}.items():
            p = patch.object(main, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_success_empty_and_data(self):
        self.assertEqual(main.classify_response({'result': {'err_cd': '000', 'list': []}}), [])
        self.assertEqual(main.classify_response({'result': {'err_cd': '000', 'list': ROWS}}), ROWS)

    def test_error_codes_and_malformed_response(self):
        for data in [None, {}, {'result': []}, {'result': {'err_cd': '010', 'list': []}},
                     {'result': {'err_cd': '020'}}, {'result': {'err_cd': '000'}},
                     {'result': {'err_cd': '000', 'list': None}}, {'result': {'err_cd': '000', 'list': [None]}}]:
            with self.subTest(data=data), self.assertRaises(main.MonitorError):
                main.classify_response(data)

    def test_invalid_json(self):
        response = Mock(status_code=200)
        response.json.side_effect = ValueError('invalid')
        with patch.object(main.requests, 'get', return_value=response), self.assertRaises(main.MonitorError):
            main.call_fisis_api('202609')

    def test_retry_transient_http_and_timeout(self):
        method = Mock(side_effect=[requests.Timeout('secret'), Mock(status_code=503), Mock(status_code=200)])
        with patch.object(main.time, 'sleep') as sleep:
            self.assertEqual(main.request_with_retry(method, 'https://example.invalid').status_code, 200)
        self.assertEqual(method.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_retry_exhaustion_redacts_secret(self):
        method = Mock(side_effect=requests.Timeout('auth=secret'))
        with patch.object(main.time, 'sleep'), self.assertRaises(main.MonitorError) as error:
            main.request_with_retry(method, 'https://example.invalid')
        self.assertEqual(method.call_count, 3)
        self.assertNotIn('secret', str(error.exception))

    def test_nonretryable_http(self):
        method = Mock(return_value=Mock(status_code=401))
        with self.assertRaises(main.MonitorError):
            main.request_with_retry(method, 'https://example.invalid')
        method.assert_called_once()

    def test_fisis_recovers_after_three_connection_timeouts(self):
        response = Mock(status_code=200)
        response.json.return_value = {'result': {'err_cd': '000', 'list': ROWS}}
        with patch.object(main.requests, 'get', side_effect=[
            requests.ConnectTimeout(), requests.ConnectTimeout(), requests.ConnectTimeout(), response,
        ]) as get, patch.object(main.time, 'sleep') as sleep:
            self.assertEqual(main.call_fisis_api('202609'), ROWS)
        self.assertEqual(get.call_count, 4)
        self.assertEqual(sleep.call_args_list, [call(5), call(15), call(30)])

    def test_fisis_connection_exhaustion_remains_a_failure(self):
        output = StringIO()
        with patch.object(main, 'get_kst_now', return_value=datetime(2026, 11, 1, tzinfo=main.KST)), \
                patch.object(main.requests, 'get', side_effect=requests.ConnectTimeout()) as get, \
                patch.object(main.time, 'sleep') as sleep, \
                patch.object(main, 'send_ntfy_notification') as send, redirect_stdout(output):
            with self.assertRaisesRegex(main.MonitorError, 'Unresolved checks/notifications: 202609'):
                main.monitor_fisis_data()
        self.assertEqual(get.call_count, 5)
        self.assertEqual(sleep.call_args_list, [call(5), call(15), call(30), call(60)])
        self.assertIn('::error::202609: FISIS lookup: ConnectTimeout (5 attempts)', output.getvalue())
        send.assert_not_called()
        self.assertEqual(main.load_state()['checkpoint'], '202606')
        self.assertFalse(self.state.exists())

    def test_missing_key(self):
        with patch.object(main, 'API_KEY', None), patch.object(main.requests, 'get') as get:
            with self.assertRaises(main.MonitorError):
                main.monitor_fisis_data()
            get.assert_not_called()
        self.assertEqual(self.legacy.read_text(), '202606')

    def test_empty_is_rechecked(self):
        with patch.object(main, 'call_fisis_api', return_value=[]) as get, patch.object(main, 'send_ntfy_notification') as send:
            main.monitor_fisis_data()
            main.monitor_fisis_data()
        self.assertEqual(get.call_count, 4)
        send.assert_not_called()
        self.assertEqual(main.load_state()['checkpoint'], '202606')

    def test_failed_notification_is_retried_without_refetch(self):
        with patch.object(main, 'call_fisis_api', side_effect=[ROWS, []]), patch.object(main, 'send_ntfy_notification', side_effect=main.MonitorError('HTTP 503')):
            with self.assertRaises(main.MonitorError):
                main.monitor_fisis_data()
        self.assertIn('202609', main.load_state()['pending'])
        self.assertEqual(main.load_state()['checkpoint'], '202606')
        with patch.object(main, 'call_fisis_api', return_value=[]) as get, patch.object(main, 'send_ntfy_notification') as send:
            main.monitor_fisis_data()
        get.assert_called_once_with('202612')
        send.assert_called_once()
        self.assertEqual(main.load_state()['checkpoint'], '202609')
        self.assertFalse(main.load_state()['pending'])

    def test_later_quarter_cannot_skip_earlier_error(self):
        with patch.object(main, 'call_fisis_api', side_effect=[main.MonitorError('FISIS err_cd=020'), ROWS]), patch.object(main, 'send_ntfy_notification') as send:
            with self.assertRaises(main.MonitorError):
                main.monitor_fisis_data()
        self.assertEqual(send.call_args.args[0], '202612')
        self.assertEqual(main.load_state()['checkpoint'], '202606')
        self.assertEqual(main.load_state()['delivered'], ['202612'])
        with patch.object(main, 'call_fisis_api', return_value=ROWS) as get, patch.object(main, 'send_ntfy_notification') as send:
            main.monitor_fisis_data()
        get.assert_called_once_with('202609')
        self.assertEqual(send.call_args.args[0], '202609')
        self.assertEqual(main.load_state()['checkpoint'], '202612')
        self.assertEqual(self.legacy.read_text().strip(), '202612')
        self.assertEqual(main.load_state()['delivered'], [])

    def test_later_quarter_cannot_skip_earlier_empty(self):
        with patch.object(main, 'call_fisis_api', side_effect=[[], ROWS]), patch.object(main, 'send_ntfy_notification'):
            main.monitor_fisis_data()
        self.assertEqual(main.load_state()['checkpoint'], '202606')
        self.assertEqual(main.load_state()['delivered'], ['202612'])

    def test_no_duplicate_after_delivery(self):
        with patch.object(main, 'call_fisis_api', return_value=ROWS) as get, patch.object(main, 'send_ntfy_notification') as send:
            main.monitor_fisis_data()
            main.monitor_fisis_data()
        self.assertEqual(get.call_count, 2)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(main.load_state()['checkpoint'], '202612')

    def test_corrupt_state_fails_closed(self):
        self.state.write_text('{broken')
        with patch.object(main, 'send_ntfy_notification') as send, self.assertRaises(ValueError):
            main.monitor_fisis_data()
        send.assert_not_called()
        self.assertEqual(self.legacy.read_text(), '202606')

    def test_state_write_failure_before_send(self):
        with patch.object(main, 'call_fisis_api', return_value=ROWS), patch.object(main, 'save_state', side_effect=OSError('disk')), patch.object(main, 'send_ntfy_notification') as send:
            with self.assertRaises(OSError):
                main.monitor_fisis_data()
            send.assert_not_called()

    def test_year_boundary(self):
        self.assertEqual(list(main.quarters_after('202609', '202704')), ['202612', '202703'])

    def test_authoritative_json_over_legacy(self):
        self.state.write_text(json.dumps({'checkpoint': '202609', 'delivered': [], 'pending': {}}))
        self.assertEqual(main.load_state()['checkpoint'], '202609')


if __name__ == '__main__':
    unittest.main()
