"""内容加密 —— 逆向自扩展 @utils/aes（模块 5SNZy）。

原始 JS：
    let a = "b4570bfa622fb19400bfc1ae1ab02576";
    let s = CryptoJS.enc.Utf8.parse(a);              // 32 字节 -> AES-256
    function encryptData(e, t = a) {
        let r = CryptoJS.enc.Utf8.parse(t);          // key 和 iv 都用同一个 WordArray
        return CryptoJS.AES.encrypt(e, r, {iv: r, mode: CBC, padding: Pkcs7}).toString();
    }

关键细节：CryptoJS 的 CBC 不校验 iv 长度，只读 iv.words[0..3]，
所以传入的 32 字节 iv 实际只有前 16 字节生效 —— 等价于 iv = key[:16]。
（直接用 32 字节 iv 喂给 pyca/cryptography 会报 Invalid IV size。）
"""
from __future__ import annotations

import base64

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

AESKEY16 = "b4570bfa622fb19400bfc1ae1ab02576"
KEY = AESKEY16.encode()          # 32 字节
IV = KEY[:16]                    # CryptoJS 只吃前 16 字节


def encrypt(plain: str, key: bytes = KEY) -> str:
    iv = key[:16]
    padder = padding.PKCS7(128).padder()
    data = padder.update(plain.encode("utf-8")) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(enc.update(data) + enc.finalize()).decode()


def decrypt(b64: str, key: bytes = KEY) -> str:
    iv = key[:16]
    raw = base64.b64decode(b64)
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    data = dec.update(raw) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(data) + unpadder.finalize()).decode("utf-8")