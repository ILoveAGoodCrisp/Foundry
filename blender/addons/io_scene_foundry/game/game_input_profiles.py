"""Hash-verified game-tool input layouts. All addresses are image-relative RVAs.

H2 stores Windows virtual keys in separate frame/time arrays. Later games use
their own keyboard enum and a native DirectInput mouse converter. Keep the
wire protocol fixed while translating through each build's keyboard table.
"""

PROFILES = {
    # Reach Sapien: player simulation (Ctrl+Q), not its editor key messages.
    'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718': dict(
        game='reach', bits=64, tool='sapien', update=0x41d470,
        pad_converter=0x746ad0, pad_aux=0x4667100, pad_aux_site=0x41d7de,
        sites=(0x40821f, 0x4b5b28, 0x71afb9),
        tick_count=0x17d0480, foreground=0x17d0e58,
        keys=0x466713c, key_times=0, blocked=0x4667134,
        mouse=0x4667470, converter=0x41d190, device_mask=0x46674d0, device_type=0x4667124,
        key_count=104, table_rva=0x18989f0,
        key_table=bytes.fromhex(
            '1b707172737475767778797a7b7c917ec031323334353637383930bdbb080951574552545955494f'
            '50dbdddc144153444647484a4b4cbade0da05a584356424e4dbcbebfa1a25ba420a55c5da3262825'
            '272d24212e2322906f6a606162636465666768696d6b6c6e'
        )),
    # halo2: x86
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36': dict(
        game='halo2', bits=32, update=0x9ff10,
        sites=(0x24c65, 0x24db1),
        focus_site=0x9aefc, focus_test=0x49270,
        pad_converter=0x49d80, pad_getter=0x11d0e0, pad_object=0xb571d8,
        tick_count=0x7a60dc, foreground=0x7a634c,
        keys=0xb569f4, key_times=0xb56af4, blocked=0xb569ea,
        mouse=0xb57000, converter=0x0, device_mask=0x0, device_type=0xb56078, device_flags=0xb5704e,
        bindings=0xbf98b8, control_mode=0xbfb044, refresh_bindings=0x9fd10,
        key_count=113, table_rva=0x0,
        key_table=bytes.fromhex(
            '1b707172737475767778797a7b2c9113c031323334353637383930bdbb080951574552545955494f'
            '50dbdddc144153444647484a4b4cbade0da05a584356424e4dbcbebfa1a25ba420a55c5da3262825'
            '272d24212e2322906f6a606162636465666768696d6b6c6e000000000000000000'
        )),
    # halo2: x86
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a': dict(
        game='halo2', bits=32, update=0xbcc10,
        sites=(0x38fa2, 0x390e9),
        focus_site=0xb8218, focus_test=0x58040,
        pad_converter=0x58c80, pad_getter=0x154470, pad_object=0xbcf678,
        tick_count=0x8131b4, foreground=0x81339c,
        keys=0xbcee94, key_times=0xbcef94, blocked=0xbcee8a,
        mouse=0xbcf4a0, converter=0x0, device_mask=0x0, device_type=0xbce518, device_flags=0xbcf4ee,
        bindings=0xcb25f8, control_mode=0xcb3cbc, refresh_bindings=0xbca10,
        key_count=113, table_rva=0x0,
        key_table=bytes.fromhex(
            '1b707172737475767778797a7b2c9113c031323334353637383930bdbb080951574552545955494f'
            '50dbdddc144153444647484a4b4cbade0da05a584356424e4dbcbebfa1a25ba420a55c5da3262825'
            '272d24212e2322906f6a606162636465666768696d6b6c6e000000000000000000'
        )),
    # halo3: x64
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602': dict(
        game='halo3', bits=64, update=0x30f7c0,
        pad_converter=0x4fc690, pad_aux=0x31536b8, pad_aux_site=0x30fc81,
        sites=(0x2f9e55, 0x382795,),
        tick_count=0xf3e388, foreground=0xf3ea98,
        keys=0x315322c, key_times=0x0, blocked=0x3153224,
        mouse=0x31534f0, converter=0x30f500, device_mask=0x3153554, device_type=0x3153214,
        key_count=108, table_rva=0xff9d60,
        key_table=bytes.fromhex(
            '1b707172737475767778797a7b7c7d7ec031323334353637383930bdbb080951574552545955494f'
            '50dbdddc144153444647484a4b4cbade0da05a584356424e4dbcbebfa1a25ba420a55c5da3262825'
            '272d24212e2322906f6a606162636465666768696d6b0d6e00000000'
        )),
    # halo3odst: x64
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d': dict(
        game='halo3odst', bits=64, update=0x331e20,
        pad_converter=0x554970, pad_aux=0x325a8b8, pad_aux_site=0x3322e1,
        sites=(0x31c5f5, 0x3a8213,),
        tick_count=0xfe2398, foreground=0xfe2a10,
        keys=0x325a42c, key_times=0x0, blocked=0x325a424,
        mouse=0x325a6f0, converter=0x331b60, device_mask=0x325a754, device_type=0x325a414,
        key_count=108, table_rva=0x10aa7d0,
        key_table=bytes.fromhex(
            '1b707172737475767778797a7b7c7d7ec031323334353637383930bdbb080951574552545955494f'
            '50dbdddc144153444647484a4b4cbade0da05a584356424e4dbcbebfa1a25ba420a55c5da3262825'
            '272d24212e2322906f6a606162636465666768696d6b0d6e00000000'
        )),
    # reach: x64
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8': dict(
        game='reach', bits=64, update=0xc2910,
        pad_converter=0x251150, pad_aux=0x3f3d840, pad_aux_site=0xc2c7e,
        sites=(0xad5bf, 0x1d0508, 0x220d79,),
        tick_count=0x1567450, foreground=0x1567910,
        keys=0x3f3d87c, key_times=0x0, blocked=0x3f3d874,
        mouse=0x3f3dbb0, converter=0xc2630, device_mask=0x3f3dc10, device_type=0x3f3d864,
        key_count=104, table_rva=0x1595c50,
        key_table=bytes.fromhex(
            '1b707172737475767778797a7b7c917ec031323334353637383930bdbb080951574552545955494f'
            '50dbdddc144153444647484a4b4cbade0da05a584356424e4dbcbebfa1a25ba420a55c5da3262825'
            '272d24212e2322906f6a606162636465666768696d6b6c6e'
        )),
    # halo4: x64
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6': dict(
        game='halo4', bits=64, update=0xccd00,
        pad_converter=0x342dc0, pad_aux=0x4518170, pad_aux_site=0xcd06e,
        sites=(0xb97fd, 0x1fb290, 0x23ca99,),
        tick_count=0x1864150, foreground=0x1864848,
        keys=0x4517c7c, key_times=0x0, blocked=0x4517c74,
        mouse=0x4517fb0, converter=0xceb00, device_mask=0x4518010, device_type=0x4517c64,
        key_count=104, table_rva=0x1894a10,
        key_table=bytes.fromhex(
            '1b707172737475767778797a7b7c917ec031323334353637383930bdbb080951574552545955494f'
            '50dbdddc144153444647484a4b4cbade0da05a584356424e4dbcbebfa1a25ba420a55c5da3262825'
            '272d24212e2322906f6a606162636465666768696d6b0d6e'
        )),
    # halo2a: x64
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47': dict(
        game='halo2a', bits=64, update=0xc9a50,
        pad_converter=0x340040, pad_aux=0x2b46cb0, pad_aux_site=0xc9dbe,
        sites=(0xb652d, 0x1f6c30, 0x238189,),
        tick_count=0x1863180, foreground=0x1863878,
        keys=0x2b467bc, key_times=0x0, blocked=0x2b467b4,
        mouse=0x2b46af0, converter=0xcb850, device_mask=0x2b46b50, device_type=0x2b467a4,
        key_count=104, table_rva=0x1892550,
        key_table=bytes.fromhex(
            '1b707172737475767778797a7b7c917ec031323334353637383930bdbb080951574552545955494f'
            '50dbdddc144153444647484a4b4cbade0da05a584356424e4dbcbebfa1a25ba420a55c5da3262825'
            '272d24212e2322906f6a606162636465666768696d6b0d6e'
        )),
}

for _digest, _profile in PROFILES.items():
    _profile['digest'] = _digest
del _digest, _profile
