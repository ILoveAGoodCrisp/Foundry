"""Exact supplied H3 builds; RVAs from native dispatch and script-runtime inspection.

Executables are never rewritten on disk. Unknown builds fail closed.
"""

PROFILES = {
    '0830110923897f72853585db3970d367f85a01aecc7f79be430a864aedbe6896': {
        'game': 'halo3', 'tool': 'tag_play', 'play': True,
        'create': 0x2a2a00, 'connect': 0x2a2320,
        'poll': 0x2a24c0, 'update': 0xe04e30,
        'endpoint': 0x4162cc0, 'disconnect': 0xe04d40,
        'delete': 0x2a2cb0, 'update_call': 0x2e2543,
        'allowlist': 0, 'allowlist_lea': 0, 'allowlist_count': 0,
        'read_assert': 0, 'write_assert': 0, 'assertion': 0, 'result_site': 0,
        'parser_offsets': (0x18, 0x3c, 0x44, 0x48),
    },
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602': {
        'game': 'halo3', 'tool': 'tag_test', 'play': False,
        'create': 0x2b67e0, 'connect': 0x2b6100,
        'poll': 0x2b62a0, 'update': 0xdfa180,
        'endpoint': 0x42bbbe0, 'disconnect': 0xdfa090,
        'delete': 0x2b6ab0, 'update_call': 0x2f9fc8,
        'allowlist': 0, 'allowlist_lea': 0, 'allowlist_count': 0,
        'read_assert': 0, 'write_assert': 0, 'assertion': 0, 'result_site': 0,
        'parser_offsets': (0x18, 0x3c, 0x44, 0x48),
    },
    'd1a233d039551520225dbe3a2d97fa3d676c52a4b706094a2a677577b26cd8d1': {
        'game': 'halo3', 'tool': 'sapien', 'play': False,
        'create': 0x23ba50, 'connect': 0x23b4b0,
        'poll': 0x23b650, 'update': 0x220f70,
        'endpoint': 0x2b035e0, 'disconnect': 0x220e80,
        'delete': 0x23bd20, 'update_call': 0x3bc378,
        'allowlist': 0, 'allowlist_lea': 0, 'allowlist_count': 0,
        'read_assert': 0, 'write_assert': 0, 'assertion': 0, 'result_site': 0,
        'parser_offsets': (0x18, 0x3c, 0x44, 0x48),
    },
    '631e357ed37ca4c5b3aec450679646749619a9aa3ce04d8570abf15e7929cf1d': {
        'game': 'halo3', 'tool': 'sapien_play', 'play': True,
        'create': 0x2323e0, 'connect': 0x231e40,
        'poll': 0x231fe0, 'update': 0x2171d0,
        'endpoint': 0x2a1cb80, 'disconnect': 0x2170e0,
        'delete': 0x232690, 'update_call': 0x39da53,
        'allowlist': 0, 'allowlist_lea': 0, 'allowlist_count': 0,
        'read_assert': 0, 'write_assert': 0, 'assertion': 0, 'result_site': 0,
        'parser_offsets': (0x18, 0x3c, 0x44, 0x48),
    },
}

# Original targets/call sites for result capture and the outgoing-packet guard.
RUNTIME = {
    'tag_play': {
        'handler': 0xe1b390, 'handler_call': 0xe05bfa,
        'eval_call': 0x3ec810, 'evaluate': 0x3e7c60,
        'syntax_pool': 0x33db6f0, 'thread_get': 0x3eedd0,
        'cleanup_call': 0x3efaf0, 'cleanup': 0x3eeae0,
        'send_call': 0xe05edf, 'send': 0xe05f60,
    },
    'tag_test': {
        'handler': 0xe0f400, 'handler_call': 0xdfaf49,
        'eval_call': 0x40835a, 'evaluate': 0x403ca0,
        'syntax_pool': 0x3489550, 'thread_get': 0x40aa60,
        'cleanup_call': 0x40b587, 'cleanup': 0x40a7e0,
        'send_call': 0xdfb22f, 'send': 0xdfb2b0,
    },
    'sapien': {
        'handler': 0x51ab00, 'handler_call': 0x221d39,
        'eval_call': 0x48300a, 'evaluate': 0x47eb00,
        'syntax_pool': 0x38410c8, 'thread_get': 0x4855b0,
        'cleanup_call': 0x486037, 'cleanup': 0x485330,
        'send_call': 0x22201f, 'send': 0x2220a0,
    },
    'sapien_play': {
        'handler': 0x504640, 'handler_call': 0x217f9a,
        'eval_call': 0x46d3f0, 'evaluate': 0x4689c0,
        'syntax_pool': 0x36ebff8, 'thread_get': 0x46f860,
        'cleanup_call': 0x4704c0, 'cleanup': 0x46f570,
        'send_call': 0x21827f, 'send': 0x218300,
    },
}
