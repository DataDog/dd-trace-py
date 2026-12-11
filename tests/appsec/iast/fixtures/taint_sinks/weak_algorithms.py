"""
CAVEAT: the line number is important to some IAST tests, be careful to modify this file and update the tests if you
make some changes
"""

import os


def parametrized_weak_hash(hash_func, method):
    import hashlib

    m = getattr(hashlib, hash_func)()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    # label parametrized_weak_hash
    getattr(m, method)()


def parametrized_safe_weak_hash(hash_func, method, usedforsecurity):
    import hashlib

    m = getattr(hashlib, hash_func)(usedforsecurity=usedforsecurity)
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    # label parametrized_safe_weak_hash
    getattr(m, method)()


def hashlib_new():
    import hashlib

    m = hashlib.new("md5")
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    # label hashlib_new
    m.digest()


def cipher_des(mode):
    from Crypto.Cipher import DES

    key = b"12345678"
    data = b"abcdefgh"
    des_cipher = DES.new(key, mode)
    # label cipher_des
    result = des_cipher.encrypt(data)
    return result


def cipher_blowfish(mode):
    from Crypto.Cipher import Blowfish

    password = b"12345678"
    data = b"abcdefgh"
    crypt_obj = Blowfish.new(password, mode)
    # label cipher_blowfish
    result = crypt_obj.encrypt(data)
    return result


def cipher_arc2(mode):
    from Crypto.Cipher import ARC2

    password = b"12345678"
    data = b"abcdefgh"
    crypt_obj = ARC2.new(password, mode)
    # label cipher_arc2
    result = crypt_obj.encrypt(data)
    return result


def cipher_arc4():
    from Crypto.Cipher import ARC4

    password = b"12345678"
    data = b"abcdefgh"
    crypt_obj = ARC4.new(password)
    # label cipher_arc4
    result = crypt_obj.encrypt(data)
    return result


def cryptography_algorithm(algorithm):
    from cryptography.hazmat.primitives.ciphers import Cipher
    from cryptography.hazmat.primitives.ciphers import algorithms
    from cryptography.hazmat.primitives.ciphers import modes

    data = b"abcdefgh"

    key = b"1234567812345678"
    iv = os.urandom(8)
    mode = modes.CBC(iv)
    if algorithm == "ARC4":
        mode = None

    algorithm = getattr(algorithms, algorithm)(key)
    cipher = Cipher(algorithm, mode=mode)
    # label cryptography_algorithm
    encryptor = cipher.encryptor()
    ct = encryptor.update(data)

    return ct


def cipher_secure():
    from Crypto.Cipher import AES

    key = b"Sixteen byte key"
    data = b"abcdefgh"
    crypt_obj = AES.new(key, AES.MODE_EAX)
    result = crypt_obj.encrypt(data)
    return result


def hashlib_new_digest(name, method, usedforsecurity=None):
    import hashlib

    kwargs = {} if usedforsecurity is None else {"usedforsecurity": usedforsecurity}
    m = hashlib.new(name, **kwargs)
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    # label hashlib_new_digest
    return getattr(m, method)()


def builtin_digest(module, constructor, method):
    import importlib

    m = getattr(importlib.import_module(module), constructor)()
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    # label builtin_digest
    return getattr(m, method)()


def pycryptodome_digest(module, method, **new_kwargs):
    import importlib

    m = importlib.import_module(module).new(**new_kwargs)
    m.update(b"Nobody inspects")
    m.update(b" the spammish repetition")
    # label pycryptodome_digest
    return getattr(m, method)()


def pycryptodome_hmac_md4():
    from Crypto.Hash import HMAC
    from Crypto.Hash import MD4

    mac = HMAC.new(b"12345678", digestmod=MD4)
    mac.update(b"Nobody inspects the spammish repetition")
    # label pycryptodome_hmac_md4
    return mac.digest()


def cryptography_finalize(algorithm_class):
    from cryptography.hazmat.primitives import hashes

    h = hashes.Hash(getattr(hashes, algorithm_class)())
    h.update(b"Nobody inspects")
    h.update(b" the spammish repetition")
    # label cryptography_finalize
    return h.finalize()


def cryptography_hash_one_shot(algorithm_class):
    from cryptography.hazmat.primitives import hashes

    algorithm = getattr(hashes, algorithm_class)()
    # label cryptography_hash_one_shot
    return hashes.Hash.hash(algorithm, b"Nobody inspects the spammish repetition")


def cryptography_ssh_fingerprint_md5():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import ssh_key_fingerprint

    public_key = Ed25519PrivateKey.generate().public_key()
    # label cryptography_ssh_fingerprint_md5
    return ssh_key_fingerprint(public_key, hashes.MD5())


def weak_hash_three_lines():
    from cryptography.hazmat.primitives import hashes

    # label weak_hash_line_one
    hashes.Hash(hashes.MD5()).finalize()
    # label weak_hash_line_two
    hashes.Hash(hashes.SHA1()).finalize()
    # label weak_hash_line_three
    hashes.Hash(hashes.MD5()).finalize()


def weak_hash_repeated_line(times):
    from cryptography.hazmat.primitives import hashes

    for _ in range(times):
        h = hashes.Hash(hashes.MD5())
        h.update(b"Nobody inspects the spammish repetition")
        # label weak_hash_repeated_line
        h.finalize()
