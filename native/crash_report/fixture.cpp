// Disposable native children for end-to-end crash-report regression tests.
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <cwchar>

__declspec(noinline) void fixture_fault() {
    *reinterpret_cast<volatile int*>(1) = 7;
}
__declspec(noinline) void fixture_caller() { fixture_fault(); }
__declspec(noinline) void fixture_assert() {
    // Deliberately uses the same diagnostic reference as the kits. The engine
    // handles this path itself and can return success despite the fatal halt.
    OutputDebugStringA("crash: beginning stack walk (no code map available)");
    OutputDebugStringA("### ASSERTION FAILED: ");
}

int wmain(int argc, wchar_t** argv) {
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);
    const wchar_t* mode = argc > 1 ? argv[1] : L"ok";
    if (!wcscmp(mode, L"crash")) fixture_caller();
    if (!wcscmp(mode, L"breakpoint")) __debugbreak();
    if (!wcscmp(mode, L"assert")) fixture_assert();
    if (!wcscmp(mode, L"handled")) {
        __try { fixture_fault(); }
        __except (EXCEPTION_EXECUTE_HANDLER) { return 0; }
    }
    if (!wcscmp(mode, L"handled-fatal")) {
        __try { fixture_fault(); }
        __except (EXCEPTION_EXECUTE_HANDLER) { fixture_assert(); return 0; }
    }
    if (!wcscmp(mode, L"wait")) Sleep(3000);
    return 0;
}
