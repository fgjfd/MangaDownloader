import base64
import io


def _require_crypto():
    try:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import unpad
    except ImportError as exc:
        raise RuntimeError('缺少 pycryptodome，无法解密图片，请 pip install pycryptodome') from exc
    return AES, unpad


def _convert_jpeg(data):
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError('缺少 Pillow，无法将图片转换为 JPEG，请 pip install Pillow') from exc
    try:
        image = Image.open(io.BytesIO(data))
        output = io.BytesIO()
        image.convert('RGB').save(output, 'JPEG', quality=92)
        return output.getvalue()
    except (OSError, ValueError) as exc:
        raise ValueError('解密后的数据不是有效图片，无法转换为 JPEG') from exc


def build_decryptor(decrypt_cfg, plugin=None):
    """Build a bytes-to-bytes decryptor from site configuration."""
    if not decrypt_cfg:
        return None
    mode = decrypt_cfg.get('mode')
    if mode == 'site_func':
        if plugin is None or not callable(getattr(plugin, 'get_decryptor', None)):
            raise RuntimeError("解密模式 site_func 需要插件提供 get_decryptor()")
        decryptor = plugin.get_decryptor()
        if not callable(decryptor):
            raise RuntimeError('插件 get_decryptor() 未返回可调用解密器')
        return decryptor
    if mode == 'aes_cbc':
        AES, unpad = _require_crypto()
        if 'key_utf8' in decrypt_cfg:
            key = str(decrypt_cfg['key_utf8']).encode('utf-8')[:32]
            if len(key) not in (16, 24, 32):
                raise ValueError('aes_cbc key_utf8 长度必须为 16、24 或 32 字节')
        else:
            try:
                key = base64.b64decode(decrypt_cfg['base64_key'], validate=True)
            except (KeyError, ValueError, TypeError) as exc:
                raise ValueError('aes_cbc 解密配置缺少有效 base64_key') from exc
        convert = decrypt_cfg.get('convert') or decrypt_cfg.get('ext')
        plain_passthrough = decrypt_cfg.get('plain_passthrough') is True

        def decrypt(data):
            is_plain = (
                data.startswith(b'\xff\xd8\xff')
                or data.startswith(b'\x89PNG')
                or data.startswith(b'GIF8')
                or (len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP')
            )
            if plain_passthrough and is_plain:
                plain = data
            else:
                if len(data) <= 16 or len(data[16:]) == 0:
                    raise ValueError('AES-CBC 密文长度不足')
                iv = data[:16]
                cipher = AES.new(key, AES.MODE_CBC, iv)
                plain = unpad(cipher.decrypt(data[16:]), AES.block_size)
            if convert in ('jpeg', 'jpg'):
                return _convert_jpeg(plain)
            return plain

        return decrypt
    raise ValueError('未知解密模式: {}'.format(mode))


def decrypt_bytes(data, decryptor):
    """Decrypt bytes and reject decryptors that return an invalid result."""
    if decryptor is None:
        return data
    if not callable(decryptor):
        raise TypeError('decryptor 必须是可调用对象')
    result = decryptor(data)
    if not isinstance(result, bytes):
        raise TypeError('解密器必须返回 bytes')
    return result


def detect_image_ext(data):
    """Return a known image extension, or None for unknown bytes."""
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith(b'\x89PNG'):
        return 'png'
    if data.startswith(b'GIF8'):
        return 'gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if len(data) >= 12 and data[4:8] == b'ftyp':
        brand = data[8:12]
        if brand in (b'avif', b'avis'):
            return 'avif'
        if brand in (b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1'):
            return 'heif'
    if data.startswith(b'BM'):
        return 'bmp'
    return None


def is_image_magic(data):
    """Return whether bytes begin with a supported image signature."""
    return detect_image_ext(data) is not None


def is_plain_image(data):
    """Alias for image magic detection used by download callers."""
    return is_image_magic(data)
