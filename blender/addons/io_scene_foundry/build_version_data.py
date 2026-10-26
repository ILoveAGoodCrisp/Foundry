"""Inspected display-only version fields; RVAs keyed by executable SHA-256."""

PROFILES = {
    # HCEEK/halo_tag_test.exe
    'fc9e2b6193c6f6d9ff988278b0d39a983747f3fdbdeca7cafadd28f1f0c53e73': dict(
        game='halo1', tool='tag_test',
        full=(0x7457D8, 'halo1 tag test pc untracked version  Jul 16 2023 15:54:15'),
    ),
    # HCEEK/sapien.exe
    '44b1208d8c663d22654072664007e2ddcbe781bd738525ddd164125757dde4c8': dict(
        game='halo1', tool='sapien',
        full=(0x4F4934, 'sapien  play pc untracked version  Jul 16 2023 15:57:13'),
    ),
    # H2EK/halo2_tag_test.exe
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36': dict(
        game='halo2', tool='tag_test',
        full=(0x7A6EAC, 'blam  debug pc untracked version  Jun 20 2023 11:27:10'),
    ),
    # H2EK/sapien.exe
    '9bc9bf6e325b84ba055f744b34c0e1104b0bb34de5d3ad9afe381af0c6549cfe': dict(
        game='halo2', tool='sapien',
        full=(0x846EBC, 'sapien  debug pc untracked version  Jun 20 2023 11:29:20'),
    ),
    # H2EKHalo/halo2_tag_test.exe
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a': dict(
        game='halo2', tool='tag_test',
        full=(0x818D38, 'blam  debug pc untracked version  Oct  9 2021 19:39:19'),
    ),
    # H2EKHalo/sapien.exe
    'ada90269ad2952e9c05b1b58ff731fd6674fffff24368f27c64a37a27d5386da': dict(
        game='halo2', tool='sapien',
        full=(0x79DEB8, 'sapien  debug pc untracked version  Nov  1 2021 06:22:02'),
    ),
    # H3EK/halo3_tag_play.exe
    '0830110923897f72853585db3970d367f85a01aecc7f79be430a864aedbe6896': dict(
        game='halo3', tool='tag_play',
        full=(0xF4B300, 'blam  play x64 untracked version  Jan  3 2024 10:03:35'),
    ),
    # H3EK/halo3_tag_test.exe
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602': dict(
        game='halo3', tool='tag_test',
        full=(0xF425E8, 'blam  test x64 untracked version  Jan  3 2024 10:10:52'),
    ),
    # H3EK/sapien.exe
    'd1a233d039551520225dbe3a2d97fa3d676c52a4b706094a2a677577b26cd8d1': dict(
        game='halo3', tool='sapien',
        full=(0xD48728, 'sapien  test x64 untracked version  Jan  3 2024 10:11:35'),
    ),
    # H3EK/sapien_play.exe
    '631e357ed37ca4c5b3aec450679646749619a9aa3ce04d8570abf15e7929cf1d': dict(
        game='halo3', tool='sapien_play',
        full=(0xD473E0, 'sapien  play x64 untracked version  Jan  3 2024 10:04:20'),
    ),
    # H3ODSTEK/atlas_tag_play.exe
    '939d481ef50f3f85e561f99007abba877cca13bcc9dbcf53004d34d28a0dc521': dict(
        game='halo3odst', tool='tag_play',
        full=(0xFF17D8, 'blam  play x64 untracked version  Sep  1 2023 10:58:33'),
    ),
    # H3ODSTEK/atlas_tag_test.exe
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d': dict(
        game='halo3odst', tool='tag_test',
        full=(0xFE6D40, 'blam  test x64 untracked version  Sep  1 2023 10:58:27'),
    ),
    # H3ODSTEK/sapien.exe
    'ecc54b409fd2c35c32d76598b8bdf7119150f2ebac559242daf884fe527d8f1c': dict(
        game='halo3odst', tool='sapien',
        full=(0xDF1ED0, 'sapien  test x64 untracked version  Sep  1 2023 10:59:41'),
    ),
    # H3ODSTEK/sapien_play.exe
    'c05d0d6958ec69e93b3c04f65160ec97a2ae45c72481f4e4d515796f3293cb35': dict(
        game='halo3odst', tool='sapien_play',
        full=(0xDF4908, 'sapien  play x64 untracked version  Sep  1 2023 10:59:54'),
    ),
    # HREK/reach_sapien.exe
    'c3c9521c7f5ee6669807072e97f5298a26b84de84153c11605baff9958fc1718': dict(
        game='reach', tool='sapien',
        date=(0x17DB9D0, 'Jul 16 2023'),
        time=(0x17DB9E0, '16:17:45'),
        label=(0x1D37D0, '4c8d05098a6301'),
    ),
    # HREK/reach_tag_play.exe
    '571afb472d766168201f8fdff24b4cc289dfc4de892fd3e8a16fc48c5e1b3467': dict(
        game='reach', tool='tag_play',
        date=(0xE35A08, 'Dec 12 2024'),
        time=(0xE35A18, '12:42:31'),
        label=(0x2EC6B, '4c8d056e7be000'),
    ),
    # HREK/reach_tag_test.exe
    'cbdd8448a87a433b0dffc0de47d06db7a18b4bf868b96b057135daa86790aba8': dict(
        game='reach', tool='tag_test',
        date=(0x156E640, 'Jul 16 2023'),
        time=(0x156E650, '16:20:07'),
        label=(0x5F060, '4c8d05a9065101'),
    ),
    # HREK/reach_tag_test_telnet.exe
    '864d71309736b9e60c065178dcf3f65a3911e313b3990778ae2a89cddbb3b57d': dict(
        game='reach', tool='tag_test',
        date=(0x1351C40, 'Dec 12 2024'),
        time=(0x1351C50, '12:41:49'),
        label=(0x5A590, '4c8d0579872f01'),
    ),
    # HREK/sapien_play.exe
    '85a4c9eafdfe929c3ac64e8df2decdfef78bfae39807d2f723507060cffbb4cb': dict(
        game='reach', tool='sapien_play',
        date=(0xFE5C18, 'Dec 12 2024'),
        time=(0xFE5C28, '12:39:20'),
        label=(0x17AF33, '4c8d054690e800'),
    ),
    # original tools/reach_tag_play.exe
    '450dffe824dde4c9866e4448491b8b41d82995dc93159260a4def07d059e732e': dict(
        game='reach', tool='tag_play',
        date=(0xFA5F38, 'Jul 16 2023'),
        time=(0xFA5F48, '16:19:17'),
        label=(0x3008B, '4c8d057e6cf700'),
    ),
    # original tools/sapien_play.exe
    '1fda21569b38c189ec88124c1a682dcced8fbee11acfd4d2605f46663b26175b': dict(
        game='reach', tool='sapien_play',
        date=(0x11570F8, 'Jul 16 2023'),
        time=(0x1157108, '16:13:27'),
        label=(0x17C3C3, '4c8d057690ff00'),
    ),
    # H4EK/halo4_tag_play.exe
    'b796a1249004ad1c1a7b1e482a4a92c57f4c6e342e1d769dbb25f69ebc6709a8': dict(
        game='halo4', tool='tag_play',
        date=(0x15872C0, 'Jun 27 2023'),
        time=(0x15872D0, '09:19:07'),
        label=(0x65E74, '4c8d0575275201'),
    ),
    # H4EK/halo4_tag_test.exe
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6': dict(
        game='halo4', tool='tag_test',
        date=(0x186F118, 'Jun 27 2023'),
        time=(0x186F128, '09:06:33'),
        label=(0x74B2E, '4c8d05abb97f01'),
    ),
    # H4EK/sapien.exe
    '21f1d17be5a50ed8c3b3ad4cca8bf549efc59531a8c5083a48047e503deb49ce': dict(
        game='halo4', tool='sapien',
        date=(0x1A53E78, 'Jun 27 2023'),
        time=(0x1A53E88, '08:53:10'),
        label=(0x219D5E, '4c8d05abe48601'),
    ),
    # H4EK/sapien_play.exe
    'f305674c1ba7417818f23d31c6161ca38e643aa3401b9f98fd6a1ff92656081a': dict(
        game='halo4', tool='sapien_play',
        date=(0x17766E0, 'Jun 27 2023'),
        time=(0x17766F0, '08:55:31'),
        label=(0x245670, '4c8d0541205501'),
    ),
    # H2AMPEK/halo2a_tag_play.exe
    'cbacb4f6c5e91948f3eeb16b1422931470221eb16de4670a8f8578015bbb465b': dict(
        game='halo2a', tool='tag_play',
        date=(0x1588300, 'Jan  3 2024'),
        time=(0x1588310, '10:44:25'),
        label=(0x64E14, '4c8d0545425201'),
    ),
    # H2AMPEK/halo2a_tag_test.exe
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47': dict(
        game='halo2a', tool='tag_test',
        date=(0x186E1C0, 'Jan  3 2024'),
        time=(0x186E1D0, '10:41:13'),
        label=(0x734DE, '4c8d057bb77f01'),
    ),
    # H2AMPEK/sapien.exe
    'fffdf8f38293e9ea0bd7de09764f12e81ffba387e5e60b48be62b79b613160a8': dict(
        game='halo2a', tool='sapien',
        date=(0x1A54F40, 'Jan  3 2024'),
        time=(0x1A54F50, '10:31:39'),
        label=(0x2195CE, '4c8d05dbfc8601'),
    ),
    # H2AMPEK/sapien_play.exe
    'a6696dea73b42c606c77eed5d73f60b4030eea1bcdce41bce4364543dd95b772': dict(
        game='halo2a', tool='sapien_play',
        date=(0x1778730, 'Jan  3 2024'),
        time=(0x1778740, '10:31:09'),
        label=(0x244A30, '4c8d05b14c5501'),
    ),
}
