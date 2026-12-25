"""_assert_public_http_url 单元回归：商品图片下载 SSRF 防御矩阵

历史上由 /tmp 一次性探针验证（eeaee5e 轮），固化为持久测试。
全部用字面量 IP 与 .invalid 保留 TLD，离线可跑、不依赖 DNS。
"""

import pytest

from app.report.image_fetcher import _assert_public_http_url


class TestReject:
    @pytest.mark.parametrize("url", [
        "ftp://cdn.example.com/a.png",       # 非 http(s) 协议
        "file:///etc/passwd",                # 本地文件协议
        "http:///a.png",                     # 缺主机名
        "http://10.0.0.5/a.png",             # 私有网段
        "http://172.16.1.1/a.png",           # 私有网段
        "http://192.168.1.5/a.png",          # 私有网段
        "http://169.254.169.254/meta",       # 链路本地（云元数据端点）
        "http://224.0.0.1/a.png",            # 多播
        "http://0.0.0.0/a.png",              # 未指定地址
        "http://240.0.0.1/a.png",            # 保留网段
        "http://nonexistent-host.invalid/a.png",  # DNS 解析失败
    ])
    def test_rejects(self, url):
        with pytest.raises(ValueError):
            _assert_public_http_url(url)


class TestAllow:
    @pytest.mark.parametrize("url", [
        "http://127.0.0.1:9377/images/x.png",  # 回环：本地开发 / e2e mock 依赖
        "http://[::1]:9377/images/x.png",      # IPv6 回环
        "http://93.184.216.34/a.png",          # 公网字面量 IP（离线可解析）
    ])
    def test_allows(self, url):
        _assert_public_http_url(url)  # 不抛即放行
