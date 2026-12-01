// Out-of-process editing-kit crash capture. Build one helper per architecture.
// All DbgHelp calls belong to this debug-loop thread. Never resume an exception
// as handled, except our own diagnostic breakpoints and the attach breakpoint.
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <dbghelp.h>
#include <filesystem>
#include <cstring>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <map>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace fs = std::filesystem;

static std::string utf8(const std::wstring& value) {
    if (value.empty()) return {};
    int size = WideCharToMultiByte(CP_UTF8, 0, value.data(), int(value.size()), nullptr, 0, nullptr, nullptr);
    std::string out(size, '\0');
    WideCharToMultiByte(CP_UTF8, 0, value.data(), int(value.size()), out.data(), size, nullptr, nullptr);
    return out;
}

static void output(const std::string& text) {
    DWORD written = 0;
    HANDLE stream = GetStdHandle(STD_OUTPUT_HANDLE);
    for (size_t offset = 0; offset < text.size();) {
        if (!WriteFile(stream, text.data() + offset, DWORD(text.size() - offset), &written, nullptr) || !written) break;
        offset += written;
    }
}

struct Site {
    DWORD64 rva = 0, address = 0;
    std::vector<BYTE> expected;
    bool active = false;
};
struct Module { DWORD64 base = 0; DWORD size = 0; std::wstring path; };
struct Snapshot {
    CONTEXT context{};
    EXCEPTION_RECORD exception{};
    DWORD thread = 0;
    ULONGLONG time = 0;
    std::string text;
    fs::path dump;
};

class Reporter {
public:
    DWORD pid = 0;
    HANDLE ready = nullptr, stop = nullptr, process = nullptr;
    fs::path image, reports;
    std::vector<Site> sites;
    std::map<DWORD, HANDLE> threads;
    std::map<DWORD64, Module> modules;
    Snapshot pending;
    bool attached = false, symbols = false, reported = false, initial_break = true;
    bool stopping = false;
    unsigned sequence = 0;

    ~Reporter() {
        remove_sites();
        discard_pending();
        if (symbols) SymCleanup(process);
        if (attached) DebugActiveProcessStop(pid);
        // Process/thread handles delivered by debug events belong to Windows.
        if (ready) CloseHandle(ready);
        if (stop) CloseHandle(stop);
    }

    bool read(DWORD64 address, void* buffer, size_t size) {
        SIZE_T count = 0;
        return ReadProcessMemory(process, reinterpret_cast<void*>(address), buffer, size, &count) && count == size;
    }

    bool write_byte(DWORD64 address, BYTE value) {
        DWORD old = 0, ignored = 0;
        void* target = reinterpret_cast<void*>(address);
        if (!VirtualProtectEx(process, target, 1, PAGE_EXECUTE_READWRITE, &old)) return false;
        SIZE_T count = 0;
        bool ok = WriteProcessMemory(process, target, &value, 1, &count) && count == 1;
        VirtualProtectEx(process, target, 1, old, &ignored);
        FlushInstructionCache(process, target, 1);
        return ok;
    }

    void remove_sites() {
        for (auto& site : sites) if (site.active) {
            BYTE current = 0;
            if (read(site.address, &current, 1) && current == 0xcc) write_byte(site.address, site.expected.front());
            site.active = false;
        }
    }

    void install_sites(DWORD64 base) {
#ifndef _WIN64
        // WOW64 may update ImageBase in the mapped header. Read its preferred
        // value from the same disk image used to prepare the instruction sites.
        DWORD pe = 0, preferred = 0;
        std::ifstream file(image, std::ios::binary);
        file.seekg(0x3c);
        file.read(reinterpret_cast<char*>(&pe), sizeof(pe));
        file.seekg(pe + 24 + 28);
        file.read(reinterpret_cast<char*>(&preferred), sizeof(preferred));
#endif
        for (auto& site : sites) {
            site.address = base + site.rva;
            std::vector<BYTE> actual(site.expected.size());
            auto expected = site.expected;
#ifndef _WIN64
            // The loader relocates x86 PUSH string pointers under ASLR. Check
            // the relocated operand as well as its opcode before instrumenting.
            if (expected.size() == 5 && expected[0] == 0x68 && file && preferred) {
                DWORD operand = 0;
                memcpy(&operand, expected.data() + 1, sizeof(operand));
                operand += DWORD(base) - preferred;
                memcpy(expected.data() + 1, &operand, sizeof(operand));
            }
#endif
            if (read(site.address, actual.data(), actual.size()) && actual == expected && actual.front() != 0xcc)
                site.active = write_byte(site.address, 0xcc);
        }
    }

    void load_module(HANDLE file, DWORD64 base, bool main_image = false) {
        wchar_t path[32768]{};
        DWORD length = file ? GetFinalPathNameByHandleW(file, path, DWORD(std::size(path)), 0) : 0;
        std::wstring name = length && length < std::size(path) ? path : main_image ? image.wstring() : L"<unknown module>";
        DWORD pe = 0, size = 0;
        if (read(base + 0x3c, &pe, sizeof(pe)) && pe < 0x100000)
            read(base + pe + 24 + 56, &size, sizeof(size));
        modules[base] = {base, size, name};
        if (symbols) SymLoadModuleExW(process, file, name.c_str(), nullptr, base, size, nullptr, 0);
    }

    std::string address(DWORD64 pc) {
        std::ostringstream line;
        line << "0x" << std::hex << std::setfill('0') << std::setw(sizeof(void*) * 2) << pc;
        auto it = modules.upper_bound(pc);
        if (it != modules.begin()) {
            --it;
            const Module& module = it->second;
            if (pc - module.base < module.size)
                line << "  " << utf8(fs::path(module.path).filename().wstring()) << "+0x" << pc - module.base;
        }
        alignas(SYMBOL_INFO) char storage[sizeof(SYMBOL_INFO) + MAX_SYM_NAME]{};
        auto symbol = reinterpret_cast<SYMBOL_INFO*>(storage);
        symbol->SizeOfStruct = sizeof(SYMBOL_INFO);
        symbol->MaxNameLen = MAX_SYM_NAME;
        DWORD64 offset = 0;
        if (symbols && SymFromAddr(process, pc, &offset, symbol))
            line << "  " << symbol->Name << "+0x" << offset;
        IMAGEHLP_LINE64 source{};
        source.SizeOfStruct = sizeof(source);
        DWORD displacement = 0;
        if (symbols && SymGetLineFromAddr64(process, pc, &displacement, &source))
            line << "  (" << source.FileName << ':' << std::dec << source.LineNumber << ')';
        return line.str();
    }

    Snapshot capture(DWORD tid, const EXCEPTION_RECORD& exception, const std::string& reason) {
        Snapshot shot;
        shot.thread = tid;
        shot.time = GetTickCount64();
        shot.exception = exception;
        shot.exception.ExceptionRecord = nullptr;
        auto it = threads.find(tid);
        shot.context.ContextFlags = CONTEXT_FULL;
        bool context_ok = it != threads.end() && GetThreadContext(it->second, &shot.context);
        std::ostringstream text;
        text << "\n========== Foundry native crash report ==========\n"
             << "Executable: " << utf8(image.wstring()) << "\nProcess: " << pid << "  Thread: " << tid
             << "  Architecture: " << (sizeof(void*) == 8 ? "x64" : "x86") << '\n'
             << reason << "\nException: " << exception_name(exception.ExceptionCode) << " (0x"
             << std::hex << std::setw(8) << std::setfill('0') << exception.ExceptionCode
             << ") at " << address(reinterpret_cast<DWORD64>(exception.ExceptionAddress)) << '\n';
        if (exception.ExceptionCode == EXCEPTION_ACCESS_VIOLATION && exception.NumberParameters >= 2) {
            auto operation = exception.ExceptionInformation[0];
            text << "Attempted to " << (operation == 0 ? "read" : operation == 1 ? "write" : "execute")
                 << " address 0x" << exception.ExceptionInformation[1] << '\n';
        }
        if (context_ok) {
            STACKFRAME64 frame{};
            DWORD machine = 0;
#ifdef _WIN64
            machine = IMAGE_FILE_MACHINE_AMD64;
            frame.AddrPC.Offset = shot.context.Rip;
            frame.AddrFrame.Offset = shot.context.Rbp;
            frame.AddrStack.Offset = shot.context.Rsp;
            text << "Registers: RIP=0x" << shot.context.Rip << " RSP=0x" << shot.context.Rsp
                 << " RBP=0x" << shot.context.Rbp << "\n  RAX=0x" << shot.context.Rax << " RBX=0x" << shot.context.Rbx
                 << " RCX=0x" << shot.context.Rcx << " RDX=0x" << shot.context.Rdx << "\n  RSI=0x" << shot.context.Rsi
                 << " RDI=0x" << shot.context.Rdi << " R8=0x" << shot.context.R8 << " R9=0x" << shot.context.R9
                 << "\n  R10=0x" << shot.context.R10 << " R11=0x" << shot.context.R11 << " R12=0x" << shot.context.R12
                 << " R13=0x" << shot.context.R13 << " R14=0x" << shot.context.R14 << " R15=0x" << shot.context.R15 << '\n';
#else
            machine = IMAGE_FILE_MACHINE_I386;
            frame.AddrPC.Offset = shot.context.Eip;
            frame.AddrFrame.Offset = shot.context.Ebp;
            frame.AddrStack.Offset = shot.context.Esp;
            text << "Registers: EIP=0x" << shot.context.Eip << " ESP=0x" << shot.context.Esp
                 << " EBP=0x" << shot.context.Ebp << "\n  EAX=0x" << shot.context.Eax << " EBX=0x" << shot.context.Ebx
                 << " ECX=0x" << shot.context.Ecx << " EDX=0x" << shot.context.Edx
                 << " ESI=0x" << shot.context.Esi << " EDI=0x" << shot.context.Edi << '\n';
#endif
            frame.AddrPC.Mode = frame.AddrFrame.Mode = frame.AddrStack.Mode = AddrModeFlat;
            CONTEXT walking = shot.context;  // StackWalk64 mutates its context.
            text << "Call stack (newest first):\n";
            DWORD64 previous_pc = 0, previous_sp = 0;
            unsigned count = 0;
            for (unsigned attempt = 0; attempt < 129 && frame.AddrPC.Offset; ++attempt) {
                if (previous_pc == frame.AddrPC.Offset && previous_sp == frame.AddrStack.Offset) {
                    // DbgHelp's first step may return the initialized frame.
                    if (attempt != 1) break;
                } else {
                    text << "  #" << std::dec << count << " " << address(frame.AddrPC.Offset) << '\n';
                    ++count;
                    previous_pc = frame.AddrPC.Offset;
                    previous_sp = frame.AddrStack.Offset;
                }
                if (!StackWalk64(machine, process, it->second, &frame, &walking, nullptr,
                                 SymFunctionTableAccess64, SymGetModuleBase64, nullptr)) break;
            }
            text << "Stack walking is best effort; missing symbols, damaged stacks or native trampolines may limit frames.\n";
        } else text << "Thread context could not be read (Windows error " << std::dec << GetLastError() << ").\n";
        text << "Loaded modules (addresses remain useful without symbols):\n";
        for (const auto& pair : modules) {
            const Module& module = pair.second;
            text << "  0x" << std::hex << module.base << " +0x" << module.size << " " << utf8(module.path) << '\n';
        }
        shot.text = text.str();
        return shot;
    }

    fs::path directory() {
        SYSTEMTIME time{};
        GetLocalTime(&time);
        std::wostringstream name;
        name << std::setfill(L'0') << std::setw(4) << time.wYear << '-' << std::setw(2) << time.wMonth << '-'
             << std::setw(2) << time.wDay << '_' << std::setw(2) << time.wHour << std::setw(2) << time.wMinute
             << std::setw(2) << time.wSecond << '_' << pid;
        fs::path folder = reports / name.str();
        fs::create_directories(folder);
        return folder;
    }

    bool dump(Snapshot& shot) {
        try {
            shot.dump = directory() / (L"pending_" + std::to_wstring(++sequence) + L".dmp");
            HANDLE file = CreateFileW(shot.dump.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, nullptr);
            if (file == INVALID_HANDLE_VALUE) { shot.dump.clear(); return false; }
            EXCEPTION_POINTERS pointers{&shot.exception, &shot.context};
            MINIDUMP_EXCEPTION_INFORMATION info{shot.thread, &pointers, FALSE};
            bool ok = MiniDumpWriteDump(process, pid, file,
                MINIDUMP_TYPE(MiniDumpNormal | MiniDumpWithThreadInfo | MiniDumpWithUnloadedModules | MiniDumpIgnoreInaccessibleMemory),
                &info, nullptr, nullptr) != FALSE;
            CloseHandle(file);
            if (!ok) { fs::remove(shot.dump); shot.dump.clear(); }
            return ok;
        } catch (const std::exception&) { shot.dump.clear(); return false; }
    }

    void discard_pending() {
        if (!pending.dump.empty()) {
            std::error_code error;
            fs::remove(pending.dump, error);
            fs::remove(pending.dump.parent_path(), error);  // Only removes an empty, owned report directory.
        }
        pending = Snapshot{};
    }

    void publish(Snapshot& shot) {
        if (reported) return;
        reported = true;
        if (shot.dump.empty()) dump(shot);
        std::string text = shot.text;
        try {
            fs::path folder = shot.dump.empty() ? directory() : shot.dump.parent_path();
            if (!shot.dump.empty()) {
                fs::path final = folder / L"crash.dmp";
                fs::copy_file(shot.dump, final, fs::copy_options::overwrite_existing);
                fs::remove(shot.dump);
                shot.dump.clear();
                text += "Crash dump: " + utf8(final.wstring()) + "\n";
            } else text += "Crash dump could not be written.\n";
            fs::path report = folder / L"crash.txt";
            text += "Saved report: " + utf8(report.wstring()) + "\n================================================\n";
            std::ofstream file(report, std::ios::binary);
            file << text;
            if (!file) text += "The text report could not be saved.\n";
        } catch (const std::exception& error) {
            text += std::string("Could not save crash artifacts: ") + error.what() + "\n";
        }
        output(text);
    }

    static bool serious(DWORD code) {
        switch (code) {
        case EXCEPTION_ACCESS_VIOLATION: case EXCEPTION_IN_PAGE_ERROR:
        case EXCEPTION_ILLEGAL_INSTRUCTION: case EXCEPTION_PRIV_INSTRUCTION:
        case EXCEPTION_INT_DIVIDE_BY_ZERO: case EXCEPTION_FLT_DIVIDE_BY_ZERO:
        case EXCEPTION_STACK_OVERFLOW: case EXCEPTION_BREAKPOINT:
        case 0xc0000374: case 0xc0000409: case 0xc0000420: return true;
        default: return false;
        }
    }

    static const char* exception_name(DWORD code) {
        switch (code) {
        case EXCEPTION_ACCESS_VIOLATION: return "EXCEPTION_ACCESS_VIOLATION";
        case EXCEPTION_IN_PAGE_ERROR: return "EXCEPTION_IN_PAGE_ERROR";
        case EXCEPTION_ILLEGAL_INSTRUCTION: return "EXCEPTION_ILLEGAL_INSTRUCTION";
        case EXCEPTION_PRIV_INSTRUCTION: return "EXCEPTION_PRIV_INSTRUCTION";
        case EXCEPTION_INT_DIVIDE_BY_ZERO: return "EXCEPTION_INT_DIVIDE_BY_ZERO";
        case EXCEPTION_FLT_DIVIDE_BY_ZERO: return "EXCEPTION_FLT_DIVIDE_BY_ZERO";
        case EXCEPTION_STACK_OVERFLOW: return "EXCEPTION_STACK_OVERFLOW";
        case EXCEPTION_BREAKPOINT: return "EXCEPTION_BREAKPOINT";
        case 0xc0000374: return "STATUS_HEAP_CORRUPTION";
        case 0xc0000409: return "STATUS_FAIL_FAST_EXCEPTION";
        case 0xc0000420: return "STATUS_ASSERTION_FAILURE";
        default: return "Native exception";
        }
    }

    bool remote_attach_break(DWORD tid) {
        // Attaching to a process created suspended can produce both a loader
        // breakpoint and a later DbgUiRemoteBreakin breakpoint. The latter can
        // arrive after the application's first exception; never replace its
        // original fault context with this debugger-generated event.
        auto thread = threads.find(tid);
        CONTEXT context{};
        context.ContextFlags = CONTEXT_CONTROL;
        if (thread == threads.end() || !GetThreadContext(thread->second, &context)) return false;
#ifdef _WIN64
        DWORD64 stack = context.Rsp;
#else
        DWORD64 stack = context.Esp;
#endif
        ULONG_PTR caller = 0;
        if (!read(stack, &caller, sizeof(caller))) return false;
        HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
        auto entry = GetProcAddress(ntdll, "DbgUiRemoteBreakin");
        if (!entry) return false;
        DWORD64 rva = reinterpret_cast<DWORD64>(entry) - reinterpret_cast<DWORD64>(ntdll);
        for (const auto& pair : modules) {
            const auto& module = pair.second;
            if (_wcsicmp(fs::path(module.path).filename().c_str(), L"ntdll.dll") == 0 &&
                caller >= module.base + rva && caller < module.base + rva + 0x100) return true;
        }
        return false;
    }

    DWORD exception(const DEBUG_EVENT& event) {
        const auto& info = event.u.Exception;
        const auto& record = info.ExceptionRecord;
        DWORD64 pc = reinterpret_cast<DWORD64>(record.ExceptionAddress);
        if (record.ExceptionCode == EXCEPTION_BREAKPOINT) {
            if (info.dwFirstChance && remote_attach_break(event.dwThreadId)) return DBG_CONTINUE;
            for (auto& site : sites) if (site.active && site.address == pc) {
                auto thread = threads.find(event.dwThreadId);
                CONTEXT context{};
                context.ContextFlags = CONTEXT_CONTROL;
                if (thread == threads.end() || !GetThreadContext(thread->second, &context) ||
                    !write_byte(pc, site.expected.front()))
                    throw std::runtime_error("Cannot restore the engine diagnostic instruction");
                site.active = false;
#ifdef _WIN64
                context.Rip = pc;
#else
                context.Eip = DWORD(pc);
#endif
                if (!SetThreadContext(thread->second, &context))
                    throw std::runtime_error("Cannot continue the engine diagnostic instruction");
                remove_sites();  // One report per process, no repeated traps.
                if (pending.time && GetTickCount64() - pending.time < 10000) publish(pending);
                else {
                    EXCEPTION_RECORD assertion{};
                    assertion.ExceptionCode = 0xc0000420;  // STATUS_ASSERTION_FAILURE
                    assertion.ExceptionAddress = reinterpret_cast<void*>(pc);
                    auto shot = capture(event.dwThreadId, assertion, "Engine fatal error / assertion reporting");
                    publish(shot);
                }
                return DBG_CONTINUE;
            }
            // Windows injects a single debugger-attachment breakpoint. It is
            // not an application exception and must not reach the tool's SEH.
            if (initial_break && info.dwFirstChance) {
                auto module = modules.upper_bound(pc);
                if (module != modules.begin()) {
                    --module;
                    if (pc - module->second.base < module->second.size &&
                        _wcsicmp(fs::path(module->second.path).filename().c_str(), L"ntdll.dll") == 0) {
                        initial_break = false;
                        return DBG_CONTINUE;
                    }
                }
            }
        }
        if (!reported && !info.dwFirstChance) {
            auto shot = capture(event.dwThreadId, record, "Unhandled native exception");
            publish(shot);
        } else if (!reported && serious(record.ExceptionCode)) {
            discard_pending();
            pending = capture(event.dwThreadId, record, "Native exception before engine fatal reporting / abnormal termination");
            dump(pending);  // Preserve memory before the engine unwinds/frees it.
        }
        return DBG_EXCEPTION_NOT_HANDLED;
    }

    void run() {
        if (!DebugActiveProcess(pid)) throw std::runtime_error("DebugActiveProcess failed: " + std::to_string(GetLastError()));
        attached = true;
        if (!DebugSetProcessKillOnExit(FALSE)) throw std::runtime_error("Cannot make the crash helper independent of the tool");
        bool done = false;
        while (!done) {
            if (!stopping && WaitForSingleObject(stop, 0) == WAIT_OBJECT_0) {
                stopping = true;
                if (process) DebugBreakProcess(process);  // Restore sites with all target threads stopped.
            }
            DEBUG_EVENT event{};
            if (!WaitForDebugEvent(&event, 250)) {
                if (GetLastError() != ERROR_SEM_TIMEOUT) break;
                if (pending.time && GetTickCount64() - pending.time >= 10000) discard_pending();
                continue;
            }
            DWORD disposition = event.dwDebugEventCode == EXCEPTION_DEBUG_EVENT ? DBG_EXCEPTION_NOT_HANDLED : DBG_CONTINUE;
            try {
                switch (event.dwDebugEventCode) {
                case CREATE_PROCESS_DEBUG_EVENT:
                    process = event.u.CreateProcessInfo.hProcess;
                    threads[event.dwThreadId] = event.u.CreateProcessInfo.hThread;
                    SymSetOptions(SYMOPT_UNDNAME | SYMOPT_DEFERRED_LOADS | SYMOPT_LOAD_LINES |
                                  SYMOPT_FAIL_CRITICAL_ERRORS | SYMOPT_NO_PROMPTS | SYMOPT_IGNORE_NT_SYMPATH);
                    symbols = SymInitializeW(process, image.parent_path().c_str(), FALSE) != FALSE;
                    load_module(event.u.CreateProcessInfo.hFile, reinterpret_cast<DWORD64>(event.u.CreateProcessInfo.lpBaseOfImage), true);
                    if (event.u.CreateProcessInfo.hFile) CloseHandle(event.u.CreateProcessInfo.hFile);
                    install_sites(reinterpret_cast<DWORD64>(event.u.CreateProcessInfo.lpBaseOfImage));
                    SetEvent(ready);
                    break;
                case CREATE_THREAD_DEBUG_EVENT: threads[event.dwThreadId] = event.u.CreateThread.hThread; break;
                case EXIT_THREAD_DEBUG_EVENT: threads.erase(event.dwThreadId); break;
                case LOAD_DLL_DEBUG_EVENT:
                    load_module(event.u.LoadDll.hFile, reinterpret_cast<DWORD64>(event.u.LoadDll.lpBaseOfDll));
                    if (event.u.LoadDll.hFile) CloseHandle(event.u.LoadDll.hFile);
                    break;
                case UNLOAD_DLL_DEBUG_EVENT:
                    if (symbols) SymUnloadModule64(process, reinterpret_cast<DWORD64>(event.u.UnloadDll.lpBaseOfDll));
                    modules.erase(reinterpret_cast<DWORD64>(event.u.UnloadDll.lpBaseOfDll));
                    break;
                case EXCEPTION_DEBUG_EVENT: disposition = exception(event); break;
                case EXIT_PROCESS_DEBUG_EVENT:
                    if (!reported && pending.time && GetTickCount64() - pending.time < 10000 && event.u.ExitProcess.dwExitCode)
                        publish(pending);
                    discard_pending();
                    remove_sites();
                    if (symbols) { SymCleanup(process); symbols = false; }
                    done = true;
                    break;
                }
            } catch (...) {
                remove_sites();
                ContinueDebugEvent(event.dwProcessId, event.dwThreadId, disposition);
                throw;
            }
            if (stopping) remove_sites();
            if (!ContinueDebugEvent(event.dwProcessId, event.dwThreadId, disposition))
                throw std::runtime_error("ContinueDebugEvent failed");
            if (done) { attached = false; process = nullptr; }
            if (stopping) break;
        }
    }
};

int wmain(int argc, wchar_t** argv) {
    Reporter reporter;
    try {
        for (int i = 1; i + 1 < argc; i += 2) {
            std::wstring key = argv[i], value = argv[i + 1];
            if (key == L"--pid") reporter.pid = std::stoul(value);
            else if (key == L"--image") reporter.image = value;
            else if (key == L"--reports") reporter.reports = value;
            else if (key == L"--ready") reporter.ready = OpenEventW(EVENT_MODIFY_STATE, FALSE, value.c_str());
            else if (key == L"--stop") reporter.stop = OpenEventW(SYNCHRONIZE, FALSE, value.c_str());
            else if (key == L"--site") {
                size_t split = value.find(L':');
                Site site;
                site.rva = std::stoull(value.substr(0, split), nullptr, 16);
                std::wstring bytes = value.substr(split + 1);
                if (split == std::wstring::npos || bytes.empty() || bytes.size() > 30 || bytes.size() % 2)
                    throw std::runtime_error("Invalid diagnostic site");
                for (size_t j = 0; j < bytes.size(); j += 2)
                    site.expected.push_back(BYTE(std::stoul(bytes.substr(j, 2), nullptr, 16)));
                reporter.sites.push_back(site);
            }
        }
        if (!reporter.pid || !reporter.ready || !reporter.stop || reporter.image.empty() || reporter.reports.empty())
            throw std::runtime_error("Missing crash helper arguments");
        reporter.run();
        return 0;
    } catch (const std::exception& error) {
        output(std::string("Foundry crash helper: ") + error.what() + "\n");
        return 1;
    }
}
