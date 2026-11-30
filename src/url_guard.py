"""出站 URL 安全校验：拒绝本机、内网、链路本地与云元数据地址。

只用于 /scrape 这类「由调用方给 URL」的入口。搜索源返回的 URL 不会在这里
预检，但它们也不会被抓取。

说明：这是在请求前做 DNS 预检，无法完全防 DNS rebinding；此外 curl 会自动
跟随重定向，http_client 会对重定向后的最终 URL 再做一次校验，但请求可能
已经到达内网地址。个人内网工具接受这个边界。
"""
import ipaddress
import logging
import socket
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

ALLOWED_SCHEMES = {"http", "https"}

# 显式列出的保留网段；is_private 等属性之外再兜一层，便于审计
BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
        "2001:db8::/32",
    )
)

BLOCKED_HOSTNAMES = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "instance-data",
}
BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


class UnsafeURLError(Exception):
    """URL 指向本机/内网/保留地址，拒绝请求。"""


def _blocked_ip(ip) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    return any(
        ip.version == net.version and ip in net for net in BLOCKED_NETWORKS
    )


def check_url(url: str) -> str:
    """返回拒绝原因；URL 可用时返回空字符串。"""
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        return f"Blocked URL: invalid URL ({exc})"

    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        return f"Blocked URL: scheme {scheme or '(none)'} is not allowed"

    try:
        hostname = parsed.hostname
    except ValueError as exc:
        return f"Blocked URL: invalid hostname ({exc})"
    host = (hostname or "").rstrip(".").lower()
    if not host:
        return "Blocked URL: missing hostname"
    if "\\" in parsed.netloc:
        return "Blocked URL: backslash in host"

    if host in BLOCKED_HOSTNAMES or host.endswith(BLOCKED_HOST_SUFFIXES):
        return f"Blocked URL: internal hostname {host}"

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _blocked_ip(literal):
            return f"Blocked URL: private/reserved address {literal}"
        return ""

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        return f"Blocked URL: invalid port ({exc})"
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except ValueError as exc:
        return f"Blocked URL: invalid port ({exc})"
    except socket.gaierror:
        # 解析失败交给请求层报错；不把临时 DNS 故障当成攻击
        return ""

    for info in infos:
        address = (info[4] or ("",))[0]
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError:
            continue
        if _blocked_ip(ip):
            return (
                f"Blocked URL: {host} resolves to private/reserved address {ip}"
            )
    return ""
