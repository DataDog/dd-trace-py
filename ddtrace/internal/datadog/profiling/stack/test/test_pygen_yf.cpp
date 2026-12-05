// Unit tests for PyGen_yf on Python 3.9 to 3.13.
//
// PyGen_yf finds the object a suspended generator is awaiting: the top of the frame's value
// stack. The stack depth and the code object size come from remote memory, so these tests check
// that PyGen_yf only reads the slot and the opcode byte it needs, however large those values are.
//
// Memory stub: copy_type/copy_generic call echion_fuzz_copy_memory, which we route to the
// buffer-backed fake process image shared with the fuzz harnesses (fuzz_memory_image.h), and
// record the largest single read.

#include <echion/tasks.h>
#include <echion/vm.h>

#include "fuzz_memory_image.h"

#include <algorithm>
#include <cstddef>
#include <cstring>
#include <utility>
#include <vector>

#include <gtest/gtest.h>

static ssize_t g_largest_read = 0;

extern "C" int
echion_fuzz_copy_memory(proc_ref_t /*proc_ref*/, const void* addr, ssize_t len, void* buf)
{
    g_largest_read = std::max(g_largest_read, len);
    return echion_fuzz_memory_image_read(addr, len, buf);
}

#if PY_VERSION_HEX < 0x030e0000

#if PY_VERSION_HEX >= 0x030b0000
using FakeFrame = _PyInterpreterFrame;
#else
using FakeFrame = PyFrameObject;
#endif

// Largest struct PyGen_yf copies; any longer read means it copied a whole array.
static constexpr size_t kLargestStructRead =
  std::max({ sizeof(FakeFrame), sizeof(PyCodeObject), sizeof(PyBytesObject) });

// The awaited object is never dereferenced, so it can sit outside the image.
static constexpr uintptr_t kAwaitedAddr = kRemoteBase + 0x40000000ULL;

static constexpr size_t
round_up(size_t n)
{
    return (n + 15) & ~static_cast<size_t>(15);
}

// Image layout, all offsets relative to kRemoteBase. The value stack comes last so a deep stack
// only grows the end of the image.
static constexpr size_t kCodeOff = 0;
static constexpr size_t kBytesOff = round_up(kCodeOff + sizeof(PyCodeObject));
static constexpr size_t kCodeBytesInImage = 16;
static constexpr size_t kInstrOff = round_up(kBytesOff + sizeof(PyBytesObject) + kCodeBytesInImage);
static constexpr size_t kFrameOff = round_up(kInstrOff + sizeof(_Py_CODEUNIT));
#if PY_VERSION_HEX >= 0x030b0000
static constexpr size_t kStackOff = kFrameOff + offsetof(_PyInterpreterFrame, localsplus);
#else
static constexpr size_t kStackOff = round_up(kFrameOff + sizeof(PyFrameObject));
#endif

// f_lasti value that puts the next opcode at byte 2 of co_code, on both 3.9 and 3.10.
static constexpr int kLasti = 0;
static constexpr size_t kNextOpcodeIdx = 2;

// 3.11+ detects a yield-from from the RESUME oparg instead of a YIELD_FROM opcode in co_code.
#if PY_VERSION_HEX < 0x030b0000
static constexpr int kYieldFromOpcode = YIELD_FROM;
#else
static constexpr int kYieldFromOpcode = 0;
#endif

template<typename T>
static void
poke(std::vector<uint8_t>& image, size_t off, T value)
{
    ASSERT_LE(off + sizeof(value), image.size());
    std::memcpy(image.data() + off, &value, sizeof(value));
}

// Builds a fake process image holding a frame suspended in a yield-from, with depth values on its
// stack (kAwaitedAddr on top) and, on 3.9 and 3.10, a code object whose co_code claims code_size
// bytes. Only the first kCodeBytesInImage bytes of co_code and min(depth, MAX_STACK_SIZE) stack
// slots are backed by the image.
static std::vector<uint8_t>
make_yield_from_image(ssize_t depth, Py_ssize_t code_size = kCodeBytesInImage, int next_opcode = kYieldFromOpcode)
{
    const size_t backed_depth = static_cast<size_t>(std::clamp<ssize_t>(depth, 1, MAX_STACK_SIZE));
    std::vector<uint8_t> image(std::max(kStackOff + backed_depth * sizeof(PyObject*), kFrameOff + sizeof(FakeFrame)),
                               0);

    if (depth >= 1 && depth <= MAX_STACK_SIZE) {
        poke(image, kStackOff + static_cast<size_t>(depth - 1) * sizeof(PyObject*), kAwaitedAddr);
    }

#if PY_VERSION_HEX >= 0x030b0000
    (void)code_size;
    (void)next_opcode;
    poke(image, kFrameOff + offsetof(_PyInterpreterFrame, stacktop), static_cast<int>(depth));
#if PY_VERSION_HEX < 0x030d0000
    // A RESUME with oparg >= 2 marks a frame suspended in a yield-from or await.
    const uint8_t resume[2] = { RESUME, 2 };
    std::memcpy(image.data() + kInstrOff, resume, sizeof(resume));
    poke(image, kFrameOff + offsetof(_PyInterpreterFrame, prev_instr), kRemoteBase + kInstrOff - sizeof(_Py_CODEUNIT));
#endif
#else
    poke(image, kBytesOff + offsetof(PyVarObject, ob_size), code_size);
    image[kBytesOff + offsetof(PyBytesObject, ob_sval) + kNextOpcodeIdx] = static_cast<uint8_t>(next_opcode);
    poke(image, kCodeOff + offsetof(PyCodeObject, co_code), kRemoteBase + kBytesOff);

    poke(image, kFrameOff + offsetof(PyFrameObject, f_code), kRemoteBase + kCodeOff);
    poke(image, kFrameOff + offsetof(PyFrameObject, f_lasti), kLasti);
#if PY_VERSION_HEX >= 0x030a0000
    poke(image, kFrameOff + offsetof(PyFrameObject, f_valuestack), kRemoteBase + kStackOff);
    poke(image, kFrameOff + offsetof(PyFrameObject, f_stackdepth), static_cast<int>(depth));
#else
    poke(image,
         kFrameOff + offsetof(PyFrameObject, f_stacktop),
         kRemoteBase + kStackOff + static_cast<size_t>(depth) * sizeof(PyObject*));
#endif
#endif

    return image;
}

class AttachedImage
{
  public:
    explicit AttachedImage(std::vector<uint8_t> image)
      : image_(std::move(image))
    {
        set_memory_image(image_.data(), image_.size());
        g_largest_read = 0;
    }

    ~AttachedImage() { set_memory_image(nullptr, 0); }

    AttachedImage(const AttachedImage&) = delete;
    AttachedImage& operator=(const AttachedImage&) = delete;

  private:
    std::vector<uint8_t> image_;
};

static PyObject*
call_pygen_yf()
{
    PyGenObject gen{};
#if PY_VERSION_HEX >= 0x030d0000
    gen.gi_frame_state = FRAME_SUSPENDED_YIELD_FROM;
#elif PY_VERSION_HEX >= 0x030b0000
    gen.gi_frame_state = FRAME_SUSPENDED;
#endif
    return PyGen_yf(&gen, reinterpret_cast<PyObject*>(kRemoteBase + kFrameOff));
}

TEST(PyGenYf, ReturnsTopOfShallowStack)
{
    AttachedImage image(make_yield_from_image(3));
    EXPECT_EQ(reinterpret_cast<uintptr_t>(call_pygen_yf()), kAwaitedAddr);
}

TEST(PyGenYf, ReadsOnlyTopSlotOfDeepStack)
{
    AttachedImage image(make_yield_from_image(MAX_STACK_SIZE));
    EXPECT_EQ(reinterpret_cast<uintptr_t>(call_pygen_yf()), kAwaitedAddr);
    EXPECT_LE(static_cast<size_t>(g_largest_read), kLargestStructRead)
      << "PyGen_yf must copy only the top stack slot, not the whole stack";
}

#if PY_VERSION_HEX >= 0x030a0000
TEST(PyGenYf, RejectsEmptyStack)
{
    AttachedImage image(make_yield_from_image(0));
    EXPECT_EQ(call_pygen_yf(), nullptr);
}

TEST(PyGenYf, RejectsStackDeeperThanLimit)
{
    AttachedImage image(make_yield_from_image(MAX_STACK_SIZE + 1));
    EXPECT_EQ(call_pygen_yf(), nullptr);
    EXPECT_LE(static_cast<size_t>(g_largest_read), kLargestStructRead);
}
#endif

#if PY_VERSION_HEX < 0x030b0000
TEST(PyGenYf, ReadsOnlyNextOpcodeOfLargeCode)
{
    AttachedImage image(make_yield_from_image(1, MAX_STRING_SIZE));
    EXPECT_EQ(reinterpret_cast<uintptr_t>(call_pygen_yf()), kAwaitedAddr);
    EXPECT_LE(static_cast<size_t>(g_largest_read), kLargestStructRead)
      << "PyGen_yf must copy only the next opcode byte, not the whole co_code";
}

TEST(PyGenYf, RejectsOtherNextOpcode)
{
    AttachedImage image(make_yield_from_image(1, kCodeBytesInImage, YIELD_VALUE));
    EXPECT_EQ(call_pygen_yf(), nullptr);
}

TEST(PyGenYf, RejectsNextOpcodePastCodeEnd)
{
    AttachedImage image(make_yield_from_image(1, kNextOpcodeIdx));
    EXPECT_EQ(call_pygen_yf(), nullptr);
}

TEST(PyGenYf, RejectsCodeLargerThanLimit)
{
    AttachedImage image(make_yield_from_image(1, MAX_STRING_SIZE + 1));
    EXPECT_EQ(call_pygen_yf(), nullptr);
}
#endif

#endif // PY_VERSION_HEX < 0x030e0000
