import re
import unittest

from app.core import friendly, progress_text


class FriendlyErrorTests(unittest.TestCase):
    def test_distinguishes_login_and_device_failures(self):
        cases = (
            ('Authentication SRP error -20101: Authentication failed', 'Apple ID 或密码不对'),
            ('Incorrect Apple ID or password', 'Apple ID 或密码不对'),
            ('Authentication SRP error -20209: Incorrect password', 'Apple ID 被苹果锁定'),
            ('Authentication SRP error 429: Failed to send SMS 2FA to devices', '苹果没能发送验证码'),
            ('Authentication SRP error 503: Failed to send 2FA to devices', '苹果没能发送验证码'),
            ('Authentication SRP error -20970: Your account information was entered incorrectly.', '苹果没认这个 Apple ID（错误 -20970，还没查到密码）'),
            ('Authentication SRP error -20970: This Apple Account is not active.', '还没激活'),
            ('Authentication SRP error -20755: This Apple Account is not active.', '还没激活'),
            ('Anisette error: IO error Permission denied (os error 13)', '没有写入权限'),
            ('HTTP request error 503 attempting to connect to https://gsa.apple.com/grandslam/GsService2', '苹果登录服务暂时拒绝'),
            ('HTTP request error 403 attempting to connect to https://gsa.apple.com/grandslam/GsService2', '拒绝了这台电脑的请求'),
            ('HTTP request error 500 attempting to connect to https://developerservices2.apple.com/x', '苹果服务器暂时出错（HTTP 500）'),
            ('HTTP request error 404 attempting to connect to https://example.com/x', 'HTTP request error 404'),
            ('Authentication SRP error -80045: This action cannot be completed at this time.', '苹果暂时不接受这次登录（错误 -80045）'),
            ('Authentication SRP error -1: Error while SRP initial authentication : Unexpected response from IDMS Server', '苹果登录服务返回异常'),
            ('Authentication SRP error -22406: Something new', 'Apple ID 登录失败（错误 -22406）'),
            ('Authentication extra step required: repair', '苹果需要你先修复这个 Apple ID'),
            ('Authentication extra step required: sa', '先完成额外验证'),
            ('Certificate error: Too many certificates and failed to revoke any', '开发证书已满'),
            ('Developer API error 9401 (HTTP Some(200)): Something went wrong [URL: https://x]', '苹果开发者服务报错（9401）：Something went wrong'),
            ("Developer API error 4550 (HTTP Some(200)): You currently don't have access to this membership resource. "
             "To resolve this issue, agree to the latest Program License Agreement in your developer account. [URL: https://x]",
             '先同意最新的开发者协议'),
            ('Bad 2FA code', '验证码不对或已过期'),
            ('Incorrect verification code', '验证码不对或已过期'),
            ('Failed to get SMS 2FA code: I/O error', '没能读取验证码'),
            ('PasswordProtected', '手机锁着屏'),
            ('Idevice error: device socket io failed', '和手机的连接断了'),
            ('Idevice error: device not found', '找不到这台手机'),
            ('Other error: Device 00008030-001 not found', '找不到这台手机'),
            ('Password input unavailable', 'Password input unavailable'),
            ('Certificate verification failed', 'Certificate verification failed'),
        )
        for detail, expected in cases:
            with self.subTest(detail=detail):
                self.assertIn(expected, friendly(f'Error: {detail}'))

    def test_network_errors_from_logs(self):
        cases = (
            # Windows 上 plumesign 报的多行 Caused by，最后一行是系统中文原文
            ('Error: Anisette error: Request Error error sending request\n\nCaused by:\n'
             '    3: tcp connect error\n    4: 由于连接方在一段时间后没有正确答复或连接的主机没有反应，连接尝试失败。 (os error 10060)',
             '网络连接超时'),
            ('Error: x\n\nCaused by:\n    5: Operation timed out (os error 60)', '网络连接超时'),
            ('Error: x\n\nCaused by:\n    5: Connection refused (os error 61)', '连不上服务器'),
            ('<urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get issuer certificate (_ssl.c:1010)>',
             '网络证书校验失败'),
            ('<urlopen error [Errno 11001] getaddrinfo failed>', '域名解析失败'),
            ('下载失败：115.190.4.240:5244：大小不对（6788571 / 10485760）', '没下载完整'),
            ('[WinError 10054] 远程主机强迫关闭了一个现有的连接。', '网络连接被中断'),
        )
        for detail, expected in cases:
            with self.subTest(detail=detail):
                self.assertIn(expected, friendly(detail))

    def test_unknown_errors_get_chinese_prefix(self):
        self.assertEqual(friendly('Enter password:\nError: Network unavailable'), '出错了：Network unavailable')
        self.assertEqual(friendly('读不到文件'), '读不到文件')
        self.assertEqual(friendly(''), '未知错误')

    def test_every_message_is_chinese(self):
        samples = (
            'Error: Authentication SRP error -20970: Your account information was entered incorrectly.',
            'Error: HTTP request error 503 attempting to connect to https://gsa.apple.com/grandslam/GsService2',
            'Error: Authentication extra step required: repair',
            'Error: Authentication SRP error -23782: A Mac with macOS version 10.13 or later is required',
            'Error: something totally unexpected',
        )
        for s in samples:
            with self.subTest(s=s):
                self.assertRegex(friendly(s)[:6], r'[\u4e00-\u9fff]')


    def test_progress_lines_are_chinese_or_hidden(self):
        cases = (
            ('Logging in...', '正在登录 Apple ID…'),
            ('Registering device: 小明的iPhone (00008030-0012)', '正在把手机「小明的iPhone」登记到 Apple ID…'),
            ('Signing bundle: C:\\tmp\\Payload\\GuoDuo.app', '正在签名 GuoDuo.app…'),
            ('Installing to device: 小明的iPhone', '正在安装到「小明的iPhone」…'),
            ('Installation complete!', '安装完成'),
            ('Saved signed package to: x.ipa', ''),
            ('copying file Payload/a.png', ''),
            ('正在登录 Apple ID…', '正在登录 Apple ID…'),
        )
        for line, expected in cases:
            with self.subTest(line=line):
                self.assertEqual(progress_text(line), expected)


if __name__ == '__main__':
    unittest.main()
