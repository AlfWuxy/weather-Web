"""供地理编码测试使用的分块 HTTP 响应。"""
import json


class FakeGeocode:
    status_code = 200

    def __init__(self, data=None, raw=None):
        self.raw = raw if raw is not None else json.dumps(data or {
            'status': '1', 'geocodes': [{'location': '120.10,30.20'}],
        }).encode()

    def iter_content(self, chunk_size):
        for start in range(0, len(self.raw), chunk_size):
            yield self.raw[start:start + chunk_size]

    def close(self):
        pass
