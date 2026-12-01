#include <cwchar>
#include "window_guard.h"

int wmain(int argc, wchar_t** argv) {
    if (argc == 4 && wcscmp(argv[1], L"--window-restore") == 0) {
        auto window = reinterpret_cast<HWND>(static_cast<uintptr_t>(_wcstoui64(argv[3], nullptr, 10)));
        return restoreGuardWindow(wcstoul(argv[2], nullptr, 10), window);
    }
    if (argc == 6 && wcscmp(argv[1], L"--window-guard") == 0) {
        return guardWindow(wcstoul(argv[2], nullptr, 10), wcstoul(argv[3], nullptr, 10), argv[4], argv[5]);
    }
    return 2;
}
