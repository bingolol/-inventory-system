"""口令哈希与临时密码生成的唯一实现。

算法沿用本项目既有的 PBKDF2-HMAC-SHA256（10 万轮）+ 每用户随机盐，
不引入第二套哈希格式；调用方只拿明文进出，不自行拼哈希。
"""
import hashlib
import secrets

PBKDF2_ITERATIONS = 100_000


def generate_salt() -> str:
    return secrets.token_hex(16)


def hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), PBKDF2_ITERATIONS
    ).hex()


def generate_temporary_password(length: int = 12) -> str:
    """一次性临时密码：字母+数字混排，排除易混字符，保证同时含两类。"""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    while True:
        candidate = "".join(secrets.choice(alphabet) for _ in range(length))
        if any(c.isalpha() for c in candidate) and any(c.isdigit() for c in candidate):
            return candidate
