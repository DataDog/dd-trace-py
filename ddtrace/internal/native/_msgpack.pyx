# Generic msgpack packer and unpacker for basic Python types.
#
# DEV: This module must not import anything from ddtrace: it is meant to be built outside of
# dd-trace-py (as part of the ddtrace-native package). Trace-specific encoders live in _encoding.
from cpython cimport *
from cpython.bytearray cimport PyByteArray_CheckExact
from libc.string cimport memcpy


cdef extern from "pack.h":
    struct msgpack_packer:
        char* buf
        size_t length
        size_t buf_size

    int msgpack_pack_nil(msgpack_packer* pk)
    int msgpack_pack_long_long(msgpack_packer* pk, long long d)
    int msgpack_pack_unsigned_long_long(msgpack_packer* pk, unsigned long long d)
    int msgpack_pack_double(msgpack_packer* pk, double d)
    int msgpack_pack_array(msgpack_packer* pk, size_t l)
    int msgpack_pack_map(msgpack_packer* pk, size_t l)
    int msgpack_pack_raw(msgpack_packer* pk, size_t l)
    int msgpack_pack_bin(msgpack_packer* pk, size_t l)
    int msgpack_pack_raw_body(msgpack_packer* pk, char* body, size_t l)
    int msgpack_pack_unicode(msgpack_packer* pk, object o, long long limit)
    int msgpack_pack_true(msgpack_packer* pk)
    int msgpack_pack_false(msgpack_packer* pk)


cdef long long ITEM_LIMIT = (2**32)-1


cdef inline int PyBytesLike_CheckExact(object o):
    return PyBytes_CheckExact(o) or PyByteArray_CheckExact(o)


cdef class Packer(object):
    """Slightly modified version of the v0.6.2 msgpack Packer
    which only supports basic Python types (int, bool, float, dict, list).

    Note that _only_ the basic types can be encoded. Subtypes of these types
    are not supported.

    - strict_type argument is removed and assumed to be True
    - use_bin_type argument is removed and assumed to be True (use the msgpack 2.0 bin type fields when possible)
    - use_single_float is removed and assumed to be False
    - autoreset is removed and assumed to be True (bytes are always returned from pack and the buffer reset)

    https://github.com/msgpack/msgpack-python/tree/v0.6.2
    """
    cdef msgpack_packer pk
    cdef object _default
    cdef object _berrors
    cdef const char *encoding
    cdef const char *unicode_errors

    def __cinit__(self):
        cdef int buf_size = 1024*1024
        self.pk.buf = <char*> PyMem_Malloc(buf_size)
        if self.pk.buf == NULL:
            raise MemoryError("Unable to allocate internal buffer.")
        self.pk.buf_size = buf_size
        self.pk.length = 0

    def __init__(self, default=None):
        if default is not None:
            if not PyCallable_Check(default):
                raise TypeError("default must be a callable.")
        self._default = default

        if PY_MAJOR_VERSION < 3:
            self.encoding = "utf-8"
        else:
            self.encoding = NULL

    def __dealloc__(self):
        PyMem_Free(self.pk.buf)
        self.pk.buf = NULL

    cdef int _pack(self, object o) except -1:
        cdef long long llval
        cdef unsigned long long ullval
        cdef double dval
        cdef char* rawval
        cdef int ret
        cdef dict d
        cdef Py_ssize_t L
        cdef int default_used = 0

        while True:
            if o is None:
                ret = msgpack_pack_nil(&self.pk)
            elif PyLong_CheckExact(o):
                try:
                    if o > 0:
                        ullval = o
                        ret = msgpack_pack_unsigned_long_long(&self.pk, ullval)
                    else:
                        llval = o
                        ret = msgpack_pack_long_long(&self.pk, llval)
                except OverflowError as oe:
                    if not default_used and self._default is not None:
                        o = self._default(o)
                        default_used = True
                        continue
                    else:
                        o = "Integer value out of range"
                        continue
            elif PyFloat_CheckExact(o):
                dval = o
                ret = msgpack_pack_double(&self.pk, dval)
            elif PyBytesLike_CheckExact(o):
                L = len(o)
                if L > ITEM_LIMIT:
                    PyErr_Format(ValueError, b"%.200s object is too large", Py_TYPE(o).tp_name)
                rawval = o
                ret = msgpack_pack_bin(&self.pk, L)
                if ret == 0:
                    ret = msgpack_pack_raw_body(&self.pk, rawval, L)
            elif PyUnicode_CheckExact(o):
                if self.encoding == NULL:
                    ret = msgpack_pack_unicode(&self.pk, o, ITEM_LIMIT)
                    if ret == -2:
                        o = f"Unicode string is too large {L}"
                        continue
                else:
                    o = PyUnicode_AsEncodedString(o, self.encoding, self.unicode_errors)
                    L = len(o)
                    if L > ITEM_LIMIT:
                        o = f"Unicode string is too large {L}"
                        continue
                    ret = msgpack_pack_raw(&self.pk, L)
                    if ret == 0:
                        rawval = o
                        ret = msgpack_pack_raw_body(&self.pk, rawval, L)
            elif PyDict_CheckExact(o):
                d = <dict>o
                L = len(d)
                if L > ITEM_LIMIT:
                    o = f"Dictionary is too large {L}"
                    continue
                ret = msgpack_pack_map(&self.pk, L)
                if ret == 0:
                    for k, v in d.items():
                        ret = self._pack(k)
                        if ret != 0:
                            break
                        ret = self._pack(v)
                        if ret != 0:
                            break
            elif PyList_CheckExact(o):
                L = Py_SIZE(o)
                if L > ITEM_LIMIT:
                    o = f"List is too large {L}"
                    continue
                ret = msgpack_pack_array(&self.pk, L)
                if ret == 0:
                    for v in o:
                        ret = self._pack(v)
                        if ret != 0:
                            break
            elif PyBool_Check(o):
                if o:
                    ret = msgpack_pack_true(&self.pk)
                else:
                    ret = msgpack_pack_false(&self.pk)
            else:
                o = f"Can not serialize [{type(o).__name__}] object"
                continue
            return ret

    cpdef pack(self, object obj):
        cdef int ret
        try:
            ret = self._pack(obj)
        except Exception:
            self.pk.length = 0

            raise
        if ret:  # should not happen.
            raise RuntimeError("internal error")

        # Reset the buffer.
        buf = PyBytes_FromStringAndSize(self.pk.buf, self.pk.length)
        self.pk.length = 0
        return buf

    def bytes(self):
        """Return internal buffer contents as bytes object"""
        return PyBytes_FromStringAndSize(self.pk.buf, self.pk.length)


def packb(o, **kwargs):
    """
    Pack object `o` and return packed bytes
    See :class:`Packer` for options.
    """
    return Packer(**kwargs).pack(o)


# Containers nest at most this deep, which bounds the recursion on malformed input. The packer has
# no such limit, so a value nested deeper than this encodes but does not decode.
cdef int MAX_UNPACK_DEPTH = 512


cdef inline Py_ssize_t _take(Py_ssize_t* pos, Py_ssize_t n, Py_ssize_t size) except -1:
    """Advance pos by n bytes and return where they start, or raise on truncated input."""
    cdef Py_ssize_t start = pos[0]
    if n < 0 or n > size - start:
        raise ValueError("msgpack data is truncated")
    pos[0] = start + n
    return start


cdef inline unsigned long long _load_be(const unsigned char* p, int n):
    cdef unsigned long long v = 0
    cdef int i
    for i in range(n):
        v = (v << 8) | p[i]
    return v


cdef inline long long _load_signed_be(const unsigned char* p, int n):
    cdef unsigned long long v = _load_be(p, n)
    cdef int shift = 64 - 8 * n
    # Sign-extend the n-byte big-endian value to 64 bits.
    return (<long long>(v << shift)) >> shift


cdef object _unpack(const unsigned char* buf, Py_ssize_t size, Py_ssize_t* pos, int depth):
    cdef Py_ssize_t start
    cdef Py_ssize_t n
    cdef Py_ssize_t i
    cdef unsigned char b
    cdef unsigned long long ull
    cdef double d
    cdef float f
    cdef unsigned int u32
    cdef list lst
    cdef dict dct

    if depth > MAX_UNPACK_DEPTH:
        raise ValueError("msgpack data is nested too deeply")

    b = buf[_take(pos, 1, size)]

    if b <= 0x7f:
        return <long>b
    if b >= 0xe0:
        return <long>(<signed char>b)
    if b == 0xc0:
        return None
    if b == 0xc2:
        return False
    if b == 0xc3:
        return True

    # Lengths of str, bin, array and map.
    if 0xa0 <= b <= 0xbf:
        n = b & 0x1f
        b = 0xd9  # decode as str
    elif 0x90 <= b <= 0x9f:
        n = b & 0x0f
        b = 0xdc  # decode as array
    elif 0x80 <= b <= 0x8f:
        n = b & 0x0f
        b = 0xde  # decode as map
    elif b == 0xd9 or b == 0xc4:
        n = <Py_ssize_t>_load_be(buf + _take(pos, 1, size), 1)
    elif b == 0xda or b == 0xc5 or b == 0xdc or b == 0xde:
        n = <Py_ssize_t>_load_be(buf + _take(pos, 2, size), 2)
        if b == 0xda:
            b = 0xd9
        elif b == 0xc5:
            b = 0xc4
    elif b == 0xdb or b == 0xc6 or b == 0xdd or b == 0xdf:
        n = <Py_ssize_t>_load_be(buf + _take(pos, 4, size), 4)
        if b == 0xdb:
            b = 0xd9
        elif b == 0xc6:
            b = 0xc4
        elif b == 0xdd:
            b = 0xdc
        else:
            b = 0xde
    elif 0xcc <= b <= 0xcf:
        n = 1 << (b - 0xcc)
        ull = _load_be(buf + _take(pos, n, size), <int>n)
        return ull
    elif 0xd0 <= b <= 0xd3:
        n = 1 << (b - 0xd0)
        return _load_signed_be(buf + _take(pos, n, size), <int>n)
    elif b == 0xca:
        u32 = <unsigned int>_load_be(buf + _take(pos, 4, size), 4)
        memcpy(&f, &u32, 4)
        return <double>f
    elif b == 0xcb:
        ull = _load_be(buf + _take(pos, 8, size), 8)
        memcpy(&d, &ull, 8)
        return d
    else:
        # Ext types: the packer never emits them.
        raise ValueError("unsupported msgpack type 0x%02x" % b)

    if b == 0xd9:
        start = _take(pos, n, size)
        return PyUnicode_DecodeUTF8(<const char*>(buf + start), n, NULL)
    if b == 0xc4:
        start = _take(pos, n, size)
        return PyBytes_FromStringAndSize(<const char*>(buf + start), n)
    if b == 0xdc:
        # Each element takes at least one byte, so a bogus length cannot over-allocate.
        if n > size - pos[0]:
            raise ValueError("msgpack data is truncated")
        lst = [None] * n
        for i in range(n):
            lst[i] = _unpack(buf, size, pos, depth + 1)
        return lst
    dct = {}
    for i in range(n):
        k = _unpack(buf, size, pos, depth + 1)
        dct[k] = _unpack(buf, size, pos, depth + 1)
    return dct


def unpackb(bytes data not None):
    """
    Unpack an object from msgpack bytes made by packb.

    Only the types the packer emits are supported: nil, bool, int, float, str, bin, array and
    map. str decodes to str, bin to bytes, array to list and map to dict.
    """
    cdef char* buf
    cdef Py_ssize_t size
    cdef Py_ssize_t pos = 0
    PyBytes_AsStringAndSize(data, &buf, &size)
    if size == 0:
        raise ValueError("msgpack data is empty")
    obj = _unpack(<const unsigned char*>buf, size, &pos, 0)
    if pos != size:
        raise ValueError("msgpack data has %d trailing bytes" % (size - pos))
    return obj
