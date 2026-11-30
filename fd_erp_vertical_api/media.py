"""商品图片对象存储（RustFS，S3 兼容；change storefront-media-rich-content）。

RustFS 在 Windows laptop 的内网 mesh（http://100.64.0.10:9000），**不对外暴露**：
商家上传经本模块写入，买家经 API 代理读取。rustfs 无独立 IAM，复用主 key + 桶前缀隔离
（`shop/<tenant>/`）。未配置对象存储时如实 NOT_WIRED。
"""
from __future__ import annotations

import uuid
from typing import Any

from fd_erp_vertical_templates.errors import TemplateError

#: 只接受栅格图；SVG 可内嵌脚本，拒绝。
TYPE_BY_EXT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
               "webp": "image/webp", "gif": "image/gif"}
MAGIC = {
    "png": b"\x89PNG\r\n\x1a\n",
    "jpeg": b"\xff\xd8\xff",
    "gif": b"GIF8",
}


def _sniff(data: bytes) -> str | None:
    """按魔数判类型：png/jpeg/gif/webp。匹配不到返回 None。"""
    if data.startswith(MAGIC["png"]):
        return "png"
    if data.startswith(MAGIC["jpeg"]):
        return "jpeg"
    if data.startswith(MAGIC["gif"]):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


class MediaStore:
    def __init__(self, settings: Any):
        self._endpoint = (getattr(settings, "rustfs_endpoint", None) or "").rstrip("/")
        self._bucket = (getattr(settings, "rustfs_bucket", None) or "fd-file").strip()
        self._region = (getattr(settings, "rustfs_region", None) or "us-east-1").strip()
        self._ak = getattr(settings, "rustfs_ak", None)
        self._sk = getattr(settings, "rustfs_sk", None)
        self._client_cache = None

    def configured(self) -> bool:
        return bool(self._endpoint and self._ak and self._sk)

    def _client(self):
        if not self.configured():
            raise TemplateError("NOT_WIRED", "未配置对象存储（RUSTFS_*），图片上传不可用")
        if self._client_cache is None:
            import boto3
            from botocore.config import Config
            self._client_cache = boto3.client(
                "s3", endpoint_url=self._endpoint,
                aws_access_key_id=self._ak, aws_secret_access_key=self._sk,
                region_name=self._region,
                config=Config(s3={"addressing_style": "path"},
                              signature_version="s3v4",
                              connect_timeout=5, read_timeout=15))
        return self._client_cache

    @staticmethod
    def _key(tenant: str, name: str) -> str:
        return f"shop/{tenant}/{name}"

    def put(self, tenant: str, data: bytes, ext: str) -> str:
        ext = ext.lower()
        if ext not in TYPE_BY_EXT:
            raise TemplateError("INVALID_ARGUMENT", f"不支持的图片类型：{ext}")
        name = f"{uuid.uuid4().hex}.{ext}"
        self._client().put_object(Bucket=self._bucket,
                                  Key=self._key(tenant, name), Body=data,
                                  ContentType=TYPE_BY_EXT[ext])
        return name

    def get(self, tenant: str, name: str) -> tuple[bytes, str]:
        try:
            resp = self._client().get_object(Bucket=self._bucket,
                                             Key=self._key(tenant, name))
        except Exception as exc:  # noqa: BLE001
            raise TemplateError("NOT_FOUND", "图片不存在") from exc
        ctype = resp.get("ContentType") or "application/octet-stream"
        return resp["Body"].read(), ctype
