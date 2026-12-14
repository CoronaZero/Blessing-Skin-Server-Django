"""客户端 IP 与代理解析信任边界（accounts/yggdrasil/oauth_bridge 共用）。

只有 REMOTE_ADDR 命中 TRUSTED_PROXY_IPS（IP 或 CIDR）时才采信代理头。
取值策略：X-Forwarded-For 的**右起第 CLIENT_IP_PROXY_DEPTH 跳**。
XFF 为追加语义：每层自有可信代理（反代/CDN）把「直接对端 IP」追加到
末尾——从右往左数，第 N 层可信代理写入的位置即真实客户端 IP：

- 单层反代（默认 depth=1）：末跳 = 反代看到的客户端 IP；
- 前置 CDN（depth=2）：末跳 = 反代看到的 CDN 节点 IP，右起第 2 跳
  = CDN 看到的客户端 IP（直连 CDN 的伪造段被剥离）。

安全语义：XFF 左侧段为客户端自带可伪造值，永远不可采信；层数必须
按部署拓扑维护——宁可少配（取到代理 IP）不可多配（多配会
采信客户端可伪造段）。XFF 跳数不足（代理未按预期追加）回落末跳，
无 XFF 回落 REMOTE_ADDR。层数经环境变量 CLIENT_IP_PROXY_DEPTH 配置
（默认 1）。白名单默认空：直连部署不采信客户端自行提供的代理头。
"""

from ipaddress import ip_address, ip_network


def is_trusted_proxy(remote_addr: str) -> bool:
    """直连对端是否属于可信代理白名单；非法地址或配置项均安全拒绝。"""
    from django.conf import settings

    try:
        address = ip_address(remote_addr)
    except (TypeError, ValueError):
        return False
    configured = getattr(settings, "TRUSTED_PROXY_IPS", []) or []
    if isinstance(configured, str):
        configured = configured.split(",")
    for raw in configured:
        try:
            network = ip_network(str(raw).strip(), strict=False)
        except ValueError:
            continue
        if address in network:
            return True
    return False


def _trusted_depth() -> int:
    from django.conf import settings

    try:
        return max(1, int(getattr(settings, "CLIENT_IP_PROXY_DEPTH", 1)))
    except (TypeError, ValueError):
        return 1


def get_client_ip(request) -> str:
    """客户端 IP：可信代理后的 XFF 右起第 N 跳；否则仅用直连对端。"""
    remote_addr = request.META.get("REMOTE_ADDR", "")
    if not is_trusted_proxy(remote_addr):
        return remote_addr
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            depth = _trusted_depth()
            if depth > 1 and len(parts) >= depth:
                return parts[-depth]
            return parts[-1]
    return remote_addr


class ProxyHeaderTrustMiddleware:
    """在 SecurityMiddleware 前剥离不可信对端提供的代理头。"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not is_trusted_proxy(request.META.get("REMOTE_ADDR", "")):
            request.META.pop("HTTP_X_FORWARDED_FOR", None)
            request.META.pop("HTTP_X_FORWARDED_PROTO", None)
        return self.get_response(request)
