"""DOT OAuth2 校验器：为 password grant 接入全站登录失败锁定。"""

from oauth2_provider.oauth2_validators import OAuth2Validator

from accounts import login_guard
from config.clientip import get_client_ip


class LoginGuardOAuth2Validator(OAuth2Validator):
    """非交互密码授权没有验证码，始终使用 IP 失败计数硬锁定。"""

    def validate_user(self, username, password, client, request, *args, **kwargs):
        http_request = self.build_http_request(request)
        ip = get_client_ip(http_request)
        if login_guard.is_hard_locked(ip):
            return False

        authenticated = super().validate_user(
            username, password, client, request, *args, **kwargs
        )
        if authenticated:
            login_guard.clear(ip)
        else:
            login_guard.record_failure(ip)
        return authenticated
