"""Inspected native background-running sites, keyed by whole-file SHA-256.

Offsets are file offsets, not process addresses. Records bypass focus-loss
pausing and enable H1 TagTest's background audio. The launcher checks the image
and original bytes, then maps the offsets into its suspended child (including WOW64).
"""

# sha256: (game, tool role, file offset, original hex, replacement hex)
BACKGROUND_PROFILES = {
    # HCEEK/halo_tag_test.exe
    'fc9e2b6193c6f6d9ff988278b0d39a983747f3fdbdeca7cafadd28f1f0c53e73':
        ('halo1', 'tag_test', 0x477C0F, '0f94c0', '33c090'),
    # HCEEK/sapien.exe
    '44b1208d8c663d22654072664007e2ddcbe781bd738525ddd164125757dde4c8':
        ('halo1', 'sapien', 0x3A6ED, '0f94c1', '33c990'),
    # H2EK/halo2_tag_test.exe
    # This build has no WM_ACTIVATEAPP pause transition in tag test.
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36':
        ('halo2', 'tag_test', 0x0, '', ''),
    # H2EK/sapien.exe
    '9bc9bf6e325b84ba055f744b34c0e1104b0bb34de5d3ad9afe381af0c6549cfe':
        ('halo2', 'sapien', 0x5A1A9, '0f94c0', '33c090'),
    # H2EKHalo/halo2_tag_test.exe
    # This build has no WM_ACTIVATEAPP pause transition in tag test.
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a':
        ('halo2', 'tag_test', 0x0, '', ''),
    # H2EKHalo/sapien.exe
    'ada90269ad2952e9c05b1b58ff731fd6674fffff24368f27c64a37a27d5386da':
        ('halo2', 'sapien', 0x75EF2, '0f94c0', '33c090'),
    # H3EK/halo3_tag_test.exe
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602':
        ('halo3', 'tag_test', 0x149DAE, '0f94c1', '33c990'),
    # H3EK/halo3_tag_play.exe
    '0830110923897f72853585db3970d367f85a01aecc7f79be430a864aedbe6896':
        ('halo3', 'tag_play', 0x146D8E, '0f94c1', '33c990'),
    # H3EK/sapien.exe
    'd1a233d039551520225dbe3a2d97fa3d676c52a4b706094a2a677577b26cd8d1':
        ('halo3', 'sapien', 0x9AE11, '0f94c1', '33c990'),
    # H3EK/sapien_play.exe
    '631e357ed37ca4c5b3aec450679646749619a9aa3ce04d8570abf15e7929cf1d':
        ('halo3', 'sapien_play', 0x97311, '0f94c1', '33c990'),
    # H3ODSTEK/atlas_tag_test.exe
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d':
        ('halo3odst', 'tag_test', 0x14D12E, '0f94c1', '33c990'),
    # H3ODSTEK/atlas_tag_play.exe
    '939d481ef50f3f85e561f99007abba877cca13bcc9dbcf53004d34d28a0dc521':
        ('halo3odst', 'tag_play', 0x148FCE, '0f94c1', '33c990'),
    # H3ODSTEK/sapien.exe
    'ecc54b409fd2c35c32d76598b8bdf7119150f2ebac559242daf884fe527d8f1c':
        ('halo3odst', 'sapien', 0xA72B1, '0f94c1', '33c990'),
    # H3ODSTEK/sapien_play.exe
    'c05d0d6958ec69e93b3c04f65160ec97a2ae45c72481f4e4d515796f3293cb35':
        ('halo3odst', 'sapien_play', 0xA2F51, '0f94c1', '33c990'),
    # HREK/reach_tag_test.exe
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8':
        ('reach', 'tag_test', 0x5BD49, '7409', 'eb09'),
    # HREK/sapien.exe
    'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718':
        ('reach', 'sapien', 0x120521, '0f94c1', '33c990'),
    # original tools/reach_tag_play.exe
    '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e':
        ('reach', 'tag_play', 0x2BEA9, '7407', 'eb07'),
    # original tools/sapien_play.exe
    '1fda21569b38c189ec88124c1a682dcced8fbee11acfd4d2605f46663b26175b':
        ('reach', 'sapien_play', 0xD4C10, '0f94c1', '33c990'),
    # HREK/reach_tag_test_telnet.exe
    '864d71309736b9e60c065178dcf3f65a3911e313b3990778ae2a89cddbb3b57d':
        ('reach', 'tag_test', 0x57279, '7409', 'eb09'),
    # HREK/reach_tag_play.exe
    '571afb472d766168201f8fdff24b4cc289dfc4de892fd3e8a16fc48c5e1b3467':
        ('reach', 'tag_play', 0x2AA89, '7407', 'eb07'),
    # HREK/sapien_play.exe
    '85a4c9eafdfe929c3ac64e8df2decdfef78bfae39807d2f723507060cffbb4cb':
        ('reach', 'sapien_play', 0xD3830, '0f94c1', '33c990'),
    # H4EK/halo4_tag_test.exe
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6':
        ('halo4', 'tag_test', 0x71E48, '7409', 'eb09'),
    # H4EK/halo4_tag_play.exe
    'b796a1249004ad1c1a7b1e482a4a92c57f4c6e342e1d769dbb25f69ebc6709a8':
        ('halo4', 'tag_play', 0x61CB5, '0f94c1', '33c990'),
    # H2AMPEK/halo2a_tag_test.exe
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47':
        ('halo2a', 'tag_test', 0x707F8, '7409', 'eb09'),
    # H2AMPEK/halo2a_tag_play.exe
    'cbacb4f6c5e91948f3eeb16b1422931470221eb16de4670a8f8578015bbb465b':
        ('halo2a', 'tag_play', 0x60C49, '0f94c1', '33c990'),
}

# CE tag test also pauses on WM_KILLFOCUS, minimization, and its explicit
# Windows-key/display-change minimize paths. Leave size/menu modal pauses
# alone. These call-site edits preserve each handler's other window work.
# sha256: additional (file offset, original hex, replacement hex) records
BACKGROUND_ADDITIONAL_SITES = {
    'fc9e2b6193c6f6d9ff988278b0d39a983747f3fdbdeca7cafadd28f1f0c53e73': (
        (0x477B59, 'e872dbffff', '9090909090'),  # WM_SIZE / SIZE_MINIMIZED
        (0x477C39, '6a01', '6a00'),            # WM_DISPLAYCHANGE minimizes
        (0x477C63, '6a01', '6a00'),            # WM_KILLFOCUS
        (0x477D73, '6a01', '6a00'),            # Windows key minimizes
        # Secondary DirectSound buffers need DSBCAPS_GLOBALFOCUS (0x8000)
        # as well as an unpaused simulation. Cover hardware/software and 2D/3D
        # creation paths; keep all existing buffer capabilities unchanged.
        (0x47EF46, 'c7442454a0000100', 'c7442454a0800100'),
        (0x47EF70, 'b8a0000100', 'b8a0800100'),
        (0x47EF79, 'c7442454a8000100', 'c7442454a8800100'),
        (0x47EF81, 'b8a8000100', 'b8a8800100'),
    ),
}
