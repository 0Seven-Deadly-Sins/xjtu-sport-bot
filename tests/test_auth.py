import logging
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import requests

from cas_auth import AuthObserver, AuthenticationError, CredentialsRejected, InteractionRequired, initial_platform_tokens, load_browser_state, read_new_platform_token, school_state
import sport_bot


def response(url, payload, status=200):
    item = Mock(url=url, status=status)
    item.json = AsyncMock(return_value=payload)
    return item


class ObserverTests(unittest.IsolatedAsyncioTestCase):
    async def test_additional_verification_is_respected(self):
        observer = AuthObserver()
        await observer.response(response('https://login.xjtu.edu.cn/cas/mfa/detect', {'code': 0, 'data': {'need': True, 'state': 'example'}}))
        self.assertIsInstance(observer.error, InteractionRequired)
        self.assertIsNone(observer.token)

    async def test_normal_safety_check_is_allowed_to_continue(self):
        observer = AuthObserver()
        await observer.response(response('https://login.xjtu.edu.cn/cas/mfa/detect', {'code': '0', 'data': {'need': False, 'state': 'example'}}))
        self.assertIsNone(observer.error)
        self.assertFalse(observer.finished.is_set())

    async def test_only_sports_platform_can_supply_token(self):
        observer = AuthObserver()
        await observer.response(response('https://other.example/szjy-boot/sso/codeLogin', {'data': {'token': 'example'}}))
        self.assertIsNone(observer.token)
        await observer.response(response('https://ipahw.xjtu.edu.cn/szjy-boot/sso/codeLogin', {'data': {'token': 'example'}}))
        self.assertEqual(observer.token, 'example')

    async def test_no_token_is_not_a_success(self):
        observer = AuthObserver()
        await observer.response(response('https://ipahw.xjtu.edu.cn/szjy-boot/sso/codeLogin', {'success': False}))
        self.assertIsNotNone(observer.error)
        self.assertIsNone(observer.token)

    async def test_server_error_message_is_not_echoed(self):
        observer = AuthObserver()
        await observer.response(response('https://login.xjtu.edu.cn/cas/mfa/detect', {'code': 1, 'message': 'example_private_username password incorrect'}))
        self.assertIsInstance(observer.error, CredentialsRejected)
        self.assertNotIn('example_private_username', str(observer.error))

    async def test_interactive_mfa_waits_for_the_user(self):
        observer = AuthObserver(interactive=True)
        await observer.response(response('https://login.xjtu.edu.cn/cas/mfa/detect', {'code': 0, 'data': {'need': True}}))
        self.assertIsNone(observer.error)
        self.assertFalse(observer.finished.is_set())

    async def test_redirects_wait_for_the_final_auth_response(self):
        observer = AuthObserver()
        redirect = response('https://ipahw.xjtu.edu.cn/szjy-boot/sso/codeLogin', {}, status=302)
        redirect.json.side_effect = ValueError('Example HTML redirect')
        await observer.response(redirect)
        self.assertIsNone(observer.error)
        self.assertFalse(observer.finished.is_set())
        redirect.json.assert_not_called()

    async def test_interactive_non_json_keeps_the_login_window_open(self):
        observer = AuthObserver(interactive=True)
        item = response('https://login.xjtu.edu.cn/cas/mfa/detect', {}, status=200)
        item.json.side_effect = ValueError('Example private response')
        await observer.response(item)
        self.assertIsNone(observer.error)
        self.assertFalse(observer.finished.is_set())

    async def test_unreadable_response_does_not_claim_success_or_abort_navigation(self):
        observer = AuthObserver()
        item = response('https://ipahw.xjtu.edu.cn/szjy-boot/sso/codeLogin', {}, status=200)
        item.headers = {'content-type': 'text/html; charset=utf-8'}
        item.json.side_effect = ValueError('example private body')
        await observer.response(item)
        self.assertIsNone(observer.token)
        self.assertIsNone(observer.error)
        self.assertIsInstance(observer.response_problem, AuthenticationError)
        self.assertNotIn('example private body', str(observer.response_problem))


class StorageTokenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.page = Mock(url='https://ipahw.xjtu.edu.cn/pages/tabbar/index')
        self.page.evaluate = AsyncMock(return_value=['new_example_token', None])
        self.context = Mock()
        self.context.request.get = AsyncMock(return_value=response('https://ipahw.xjtu.edu.cn/szjy-boot/api/v1/system/user/getInfo', {'success': True, 'code': 200}))

    async def test_new_storage_token_requires_a_real_read_only_check(self):
        self.assertEqual(await read_new_platform_token(self.page, self.context, set()), 'new_example_token')
        self.context.request.get.assert_awaited_once()
        self.assertIn('/api/v1/system/user/getInfo', self.context.request.get.call_args.args[0])

    async def test_existing_seed_token_cannot_prove_renewal(self):
        self.assertIsNone(await read_new_platform_token(self.page, self.context, {'new_example_token'}))
        self.context.request.get.assert_not_called()

    async def test_rejected_token_does_not_complete_login(self):
        self.context.request.get.return_value.json.return_value = {'success': False, 'code': 401}
        self.assertIsNone(await read_new_platform_token(self.page, self.context, set()))

    async def test_other_origins_cannot_supply_tokens(self):
        self.page.url = 'https://other.example/'
        self.assertIsNone(await read_new_platform_token(self.page, self.context, set()))
        self.page.evaluate.assert_not_called()

    def test_seed_tokens_are_scoped_and_accept_both_storage_names(self):
        state = {'origins': [
            {'origin': 'https://ipahw.xjtu.edu.cn', 'localStorage': [{'name': 'token', 'value': 'example_old'}, {'name': '_token', 'value': '{"data":"example_wrapped"}'}]},
            {'origin': 'https://other.example', 'localStorage': [{'name': 'token', 'value': 'untrusted'}]},
        ]}
        self.assertEqual(initial_platform_tokens(state), {'example_old', 'example_wrapped'})


class StateTests(unittest.TestCase):
    def test_export_is_scoped_and_omits_saved_passwords(self):
        state = school_state({
            'cookies': [{'domain': '.xjtu.edu.cn', 'name': 'example'}, {'domain': '.other.example', 'name': 'private'}],
            'origins': [
                {'origin': 'https://login.xjtu.edu.cn', 'localStorage': [{'name': 'fpVisitorId', 'value': 'example'}, {'name': 'password', 'value': 'private'}]},
                {'origin': 'https://other.example', 'localStorage': []},
            ],
        })
        self.assertEqual(len(state['cookies']), 1)
        self.assertEqual(len(state['origins']), 1)
        self.assertEqual([item['name'] for item in state['origins'][0]['localStorage']], ['fpVisitorId'])

    def test_empty_or_invalid_state_is_handled(self):
        self.assertIsNone(load_browser_state(''))
        with self.assertRaises(AuthenticationError):
            load_browser_state('not json')
        with self.assertRaises(AuthenticationError):
            load_browser_state('{"cookies": [], "origins": []}')


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.summary = Path(directory.name) / "summary.md"
        env = patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(self.summary))
        env.start()
        self.addCleanup(env.stop)
        self.config = patch.multiple(sport_bot.Config, TOKEN='', USER='example_student', PASSWORD='example_password', SEND_EMAIL=False)
        self.config.start()
        self.addCleanup(self.config.stop)
        self.verify = patch('sport_bot.verify_token', return_value='example_token')
        self.verify.start()
        self.addCleanup(self.verify.stop)

    @patch('sport_bot.sign_operation')
    @patch('sport_bot.authenticate', return_value='example_token')
    def test_auth_only_cannot_sign(self, auth, operation):
        self.assertEqual(sport_bot.run(auth_only=True), 0)
        operation.assert_not_called()

    @patch('sport_bot.report_interaction_required')
    @patch('sport_bot.sign_operation')
    @patch('sport_bot.authenticate', side_effect=InteractionRequired('Example verification required'))
    def test_challenge_has_distinct_exit_status(self, auth, operation, report):
        self.assertEqual(sport_bot.run(auth_only=True), 2)
        operation.assert_not_called()
        report.assert_called_once_with()

    @patch('sport_bot.time.sleep')
    @patch('sport_bot.sign_operation', return_value=sport_bot.SignResult.FAILED)
    @patch('sport_bot.authenticate', return_value='example_token')
    def test_failed_signin_cannot_trigger_signout(self, auth, operation, sleep):
        self.assertEqual(sport_bot.run(), 1)
        self.assertEqual(operation.call_count, 1)
        sleep.assert_not_called()

    @patch('sport_bot.time.sleep')
    @patch('sport_bot.sign_operation', return_value=sport_bot.SignResult.SUCCESS)
    @patch('sport_bot.authenticate', return_value='example_token')
    def test_successful_run_preserves_the_wait(self, auth, operation, sleep):
        self.assertEqual(sport_bot.run(), 0)
        self.assertEqual(operation.call_count, 2)
        sleep.assert_called_once_with(31 * 60)
        self.assertIn("签退成功", self.summary.read_text(encoding="utf-8"))

    @patch.object(sport_bot.Config, 'SEND_EMAIL', True)
    @patch('sport_bot.send_email')
    @patch('sport_bot.time.sleep')
    @patch('sport_bot.requests.post')
    @patch('sport_bot.authenticate', return_value='example_token')
    def test_existing_credit_skips_wait_signout_and_failure_email(self, auth, post, sleep, email):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {
            'success': False, 'msg': '你今天已经获得了锻炼积分，请明天继续',
        }
        self.assertEqual(sport_bot.run(), 0)
        post.assert_called_once()
        self.assertTrue(post.call_args.args[0].endswith('/signRun'))
        sleep.assert_not_called()
        email.assert_not_called()
        self.assertIn('未新增签到', self.summary.read_text(encoding='utf-8'))

    @patch('sport_bot.time.sleep')
    @patch('sport_bot.requests.post')
    @patch('sport_bot.authenticate', return_value='example_token')
    def test_other_rejections_still_fail(self, auth, post, sleep):
        post.return_value.status_code = 200
        for payload in [
            {'success': False, 'msg': '今天已经签到，请先签退'},
            {'success': False, 'msg': '未获得锻炼积分，请明天继续'},
            {'code': 403, 'success': True, 'msg': sport_bot.ALREADY_CREDITED_MESSAGE},
            {'code': '401', 'msg': sport_bot.ALREADY_CREDITED_MESSAGE},
        ]:
            with self.subTest(payload=payload):
                post.reset_mock()
                post.return_value.json.return_value = payload
                self.assertEqual(sport_bot.run(), 1)
                post.assert_called_once()
                sleep.assert_not_called()
                self.assertFalse(self.summary.exists())

    @patch('sport_bot.time.sleep')
    @patch('sport_bot.requests.post')
    @patch('sport_bot.authenticate', return_value='example_token')
    def test_credit_message_does_not_mask_signout_failure(self, auth, post, sleep):
        post.return_value.status_code = 200
        post.return_value.json.side_effect = [
            {'success': True},
            {'success': False, 'msg': sport_bot.ALREADY_CREDITED_MESSAGE},
        ]
        self.assertEqual(sport_bot.run(), 1)
        self.assertEqual(post.call_count, 2)
        self.assertFalse(self.summary.exists())

    @patch('sport_bot.time.sleep')
    @patch('sport_bot.requests.post', side_effect=requests.Timeout)
    @patch('sport_bot.authenticate', return_value='example_token')
    def test_write_timeout_is_not_retried(self, auth, post, sleep):
        self.assertEqual(sport_bot.run(), 1)
        post.assert_called_once()
        sleep.assert_not_called()

    @patch('sport_bot.requests.post')
    def test_redirect_cannot_replay_a_write(self, post):
        post.return_value.status_code = 307
        result = sport_bot.sign_operation(sport_bot.SIGN_IN_URL, {}, 'example_token', '签到')
        self.assertIs(result, sport_bot.SignResult.FAILED)
        self.assertFalse(post.call_args.kwargs['allow_redirects'])
        post.return_value.json.assert_not_called()

    def test_secret_redaction(self):
        record = logging.LogRecord('example', logging.INFO, '', 0, 'User=%s password=%s', ('example_student', 'example_password'), None)
        sport_bot.RedactSecrets(['example_student', 'example_password']).filter(record)
        self.assertEqual(record.getMessage(), 'User=*** password=***')

    @patch('sport_bot.requests.post')
    def test_false_string_cannot_report_success(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {'success': 'false', 'msg': 'Example rejected'}
        result = sport_bot.sign_operation('https://example.invalid', {}, 'example_token', 'Example operation')
        self.assertIs(result, sport_bot.SignResult.FAILED)


if __name__ == '__main__':
    unittest.main()
