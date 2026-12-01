import unittest

from app.core import friendly


class FriendlyErrorTests(unittest.TestCase):
    def test_distinguishes_login_and_device_failures(self):
        cases = (
            ('Authentication SRP error -20101: Authentication failed', 'Apple ID 或密码不对'),
            ('Incorrect Apple ID or password', 'Apple ID 或密码不对'),
            ('Authentication SRP error -20209: Incorrect password', 'Apple ID 被苹果锁定'),
            ('Authentication SRP error 429: Failed to send SMS 2FA to devices', '苹果没能发送验证码'),
            ('Authentication SRP error 503: Failed to send 2FA to devices', '苹果没能发送验证码'),
            ('Authentication SRP error -20970: Your account information was entered incorrectly.', '苹果找不到这个 Apple ID'),
            ('Authentication SRP error -20970: This Apple Account is not active.', '还没激活'),
            ('Authentication SRP error -20755: This Apple Account is not active.', '还没激活'),
            ('HTTP request error 503 attempting to connect to https://gsa.apple.com/grandslam/GsService2', '苹果登录服务暂时拒绝'),
            ('HTTP request error 404 attempting to connect to https://example.com/x', 'HTTP request error 404'),
            ('Bad 2FA code', '验证码不对或已过期'),
            ('Incorrect verification code', '验证码不对或已过期'),
            ('Failed to get SMS 2FA code: I/O error', '没能读取验证码'),
            ('PasswordProtected', '手机锁着屏'),
            ('Password input unavailable', 'Password input unavailable'),
            ('Certificate verification failed', 'Certificate verification failed'),
        )
        for detail, expected in cases:
            with self.subTest(detail=detail):
                self.assertIn(expected, friendly(f'Error: {detail}'))

    def test_ignores_password_words_in_earlier_output(self):
        self.assertEqual(
            friendly('Enter password:\nError: Network unavailable'),
            'Error: Network unavailable',
        )
