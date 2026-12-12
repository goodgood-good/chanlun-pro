"""将保存的网络路由应用于每个新的公开市场数据请求。"""
import requests

from chanlun.utils import config_get_proxy


class ConfiguredProxySession(requests.Session):
    def __init__(self, proxy_reader=None):
        super().__init__()
        self.trust_env = False
        self._proxy_reader = proxy_reader or config_get_proxy

    def request(self, method, url, **kwargs):
        proxy = self._proxy_reader()
        address = f"http://{proxy['host']}:{proxy['port']}" if proxy.get("host") else None
        # A 请求级映射允许已运行的请求在其捕获的路由上完成。直接访问也会覆盖任何过时的客户端代理。
        kwargs["proxies"] = {"http": address, "https": address} if address else {}
        return super().request(method, url, **kwargs)
