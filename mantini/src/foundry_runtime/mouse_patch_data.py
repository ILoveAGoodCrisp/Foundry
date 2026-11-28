"""Verified native TagTest mouse hooks. RVAs; no executable files are edited."""

PROFILES = {
    # halo3 tag_play (halo3_tag_play.exe)
    '0830110923897f72853585db3970d367f85a01aecc7f79be430a864aedbe6896': dict(
        game='halo3', tool='tag_play', bits=64,
        device=0x30A7260, enabled=0x30A6DD7,
        initialize=0x2F6B60, defwindow=0xF48AD8,
        sites=(
            ('initialize', 0x1475B0, 'e8abf51a00'),
            ('toggle', 0x60FCB0, '40534883ec'),
            ('window', 0x147A2E, 'ff15a410e000'),
        ),
    ),
    # halo3 tag_test (halo3_tag_test.exe)
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602': dict(
        game='halo3', tool='tag_test', bits=64,
        device=0x31536B0, enabled=0x3153227,
        initialize=0x30E590, defwindow=0xF3EAC0,
        sites=(
            ('initialize', 0x14A57E, 'e80d401c00'),
            ('toggle', 0x618370, '40534883ec'),
            ('window', 0x14AA4E, 'ff156c40df00'),
        ),
    ),
    # halo3odst tag_play (atlas_tag_play.exe)
    '939d481ef50f3f85e561f99007abba877cca13bcc9dbcf53004d34d28a0dc521': dict(
        game='halo3odst', tool='tag_play', bits=64,
        device=0x31ABE00, enabled=0x31AB977,
        initialize=0x315220, defwindow=0xFEEAC0,
        sites=(
            ('initialize', 0x1497F0, 'e82bba1c00'),
            ('toggle', 0x66EDE0, '40534883ec'),
            ('window', 0x149C6E, 'ff154c4eea00'),
        ),
    ),
    # halo3odst tag_test (atlas_tag_test.exe)
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d': dict(
        game='halo3odst', tool='tag_test', bits=64,
        device=0x325A8B0, enabled=0x325A427,
        initialize=0x330C00, defwindow=0xFE2A70,
        sites=(
            ('initialize', 0x14D8FE, 'e8fd321e00'),
            ('toggle', 0x67AE40, '40534883ec'),
            ('window', 0x14DDCE, 'ff159c4ce900'),
        ),
    ),
    # reach tag_play (reach_tag_play.exe)
    '571afb472d766168201f8fdff24b4cc289dfc4de892fd3e8a16fc48c5e1b3467': dict(
        game='reach', tool='tag_play', bits=64,
        device=0x4871430, enabled=0x4870F47,
        initialize=0x5CAC0, defwindow=0xD66730,
        sites=(
            ('initialize', 0x2A1A0, 'e81b290300'),
            ('toggle', 0x202798, '4883ec2884'),
            ('window', 0x2B662, 'ff15c8b0d300'),
        ),
    ),
    # reach tag_test (reach_tag_test.exe)
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8': dict(
        game='reach', tool='tag_test', bits=64,
        device=0x3F3DD60, enabled=0x3F3D877,
        initialize=0xC16B0, defwindow=0x15678F8,
        sites=(
            ('initialize', 0x5C15D, 'e84e550600'),
            ('toggle', 0x46E3F0, '40534883ec'),
            ('window', 0x5C976, 'ff157caf5001'),
        ),
    ),
    # reach tag_test (reach_tag_test_telnet.exe)
    '864d71309736b9e60c065178dcf3f65a3911e313b3990778ae2a89cddbb3b57d': dict(
        game='reach', tool='tag_test', bits=64,
        device=0x3B7DEF0, enabled=0x3B7DA07,
        initialize=0xBC430, defwindow=0x134B940,
        sites=(
            ('initialize', 0x5768D, 'e89e4d0600'),
            ('toggle', 0x45F770, '40534883ec'),
            ('window', 0x57EA6, 'ff15943a2f01'),
        ),
    ),
    # reach tag_play (reach_tag_play.exe)
    '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e': dict(
        game='reach', tool='tag_play', bits=64,
        device=0x4DAB060, enabled=0x4DAAB77,
        initialize=0x5E924, defwindow=0xED4860,
        sites=(
            ('initialize', 0x2B5C0, 'e85f330300'),
            ('toggle', 0x20A310, '4883ec2884'),
            ('window', 0x2CA82, 'ff15d87dea00'),
        ),
    ),
    # halo4 tag_play (halo4_tag_play.exe)
    'b796a1249004ad1c1a7b1e482a4a92c57f4c6e342e1d769dbb25f69ebc6709a8': dict(
        game='halo4', tool='tag_play', bits=64,
        device=0x4339B68, enabled=0x4339677,
        initialize=0xA7924, defwindow=0x14546E0,
        sites=(
            ('initialize', 0x1D35D, 'e8c2a50800'),
            ('toggle', 0x43DDCC, '4883ec2884'),
            ('window', 0x6289A, 'ff15401e3f01'),
        ),
    ),
    # halo4 tag_test (halo4_tag_test.exe)
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6': dict(
        game='halo4', tool='tag_test', bits=64,
        device=0x4518168, enabled=0x4517C77,
        initialize=0xCDD10, defwindow=0x18647F8,
        sites=(
            ('initialize', 0x721BE, 'e84dbb0500'),
            ('toggle', 0x5260C0, '40534883ec'),
            ('window', 0x72A75, 'ff157d1d7f01'),
        ),
    ),
    # halo2a tag_play (halo2a_tag_play.exe)
    'cbacb4f6c5e91948f3eeb16b1422931470221eb16de4670a8f8578015bbb465b': dict(
        game='halo2a', tool='tag_play', bits=64,
        device=0x29A1758, enabled=0x29A1267,
        initialize=0xA559C, defwindow=0x14556D0,
        sites=(
            ('initialize', 0x1D311, 'e886820800'),
            ('toggle', 0x43DC5C, '4883ec2884'),
            ('window', 0x6182E, 'ff159c3e3f01'),
        ),
    ),
    # halo2a tag_test (halo2a_tag_test.exe)
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47': dict(
        game='halo2a', tool='tag_test', bits=64,
        device=0x2B46CA8, enabled=0x2B467B7,
        initialize=0xCAA60, defwindow=0x1863840,
        sites=(
            ('initialize', 0x7103D, 'e81e9a0500'),
            ('toggle', 0x523280, '40534883ec'),
            ('window', 0x71425, 'ff1515247f01'),
        ),
    ),
    # H2EK/halo2_tag_test.exe
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36': dict(
        game='halo2', tool="tag_test", bits=32,
        device=0xB571C8, secondary=0xB571D0, enabled=0,
        initialize=0x49140, defwindow=0x7A6310, key_state=0x0,
        sites=(
            ('initialize', 0x4902E, 'e80d010000'),
            ('toggle', 0x1E25D0, '558bece828'),
            # Mouse buttons are consumed before DefWindowProc. Intercept the
            # WndProc entry, replaying its complete, position-independent prologue.
            ('window_entry', 0x89A5, '558bec83ec20'),
        ),
    ),
    # H2EKHalo/halo2_tag_test.exe
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a': dict(
        game='halo2', tool="tag_test", bits=32,
        device=0xBCF668, secondary=0xBCF670, enabled=0,
        initialize=0x57F10, defwindow=0x813360, key_state=0x0,
        sites=(
            ('initialize', 0x57DFE, 'e80d010000'),
            ('toggle', 0x23EC10, '558bece878'),
            ('window_entry', 0xD050, '558bec83ec20'),
        ),
    ),
    # HCEEK/halo_tag_test.exe
    'fc9e2b6193c6f6d9ff988278b0d39a983747f3fdbdeca7cafadd28f1f0c53e73': dict(
        game='halo1', tool="tag_test", bits=32,
        device=0x4E49A68, secondary=0x0, enabled=0,
        initialize=0x1C4F00, defwindow=0x626450, key_state=0x6264A4,
        foreground=0x626434, load_cursor=0x6264B0, set_cursor=0x6264B4,
        window_entry_call=0x476250,
        sites=(
            ('initialize', 0x476716, 'e8e5e7d4ff'),
            ('window_entry', 0x4785E0, '83ec20e868dcffff'),
        ),
    ),
}
