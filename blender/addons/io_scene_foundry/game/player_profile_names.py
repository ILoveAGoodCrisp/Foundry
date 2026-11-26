"""Verified gamertag sources for saved profiles, changed only in owned launches.

The native bounded UTF-16 copies remain in place. Their source points to a
literal name, or their leaf name getter returns it, with no formatting step.
"""
from dataclasses import dataclass
import hashlib
from pathlib import Path
import struct


@dataclass(frozen=True)
class Build:
    game: str
    tool: str
    site: int
    original: str
    kind: str
    data: int
    data_rva: int
    extra_sites: tuple = ()


BUILDS = {
    'fc9e2b6193c6f6d9ff988278b0d39a983747f3fdbdeca7cafadd28f1f0c53e73':
        Build('halo1','tag_test',0x2a6400,'694424048800000005f09d4905c3','eax32',0x7d73c0,0x7d87c0),
    'd0b71186d3948c48ddd02e2ccb88fa13e77e25a3d8f7fa60922f23a2a0073e36':
        Build('halo2','tag_test',0x69e12,'684ca8e100','push32',0xa403c0,0xa40fc0),
    'c29f416780aec399c2412f708c32ccc10e6d6dae90a39400702e9ed9830ce35a':
        Build('halo2','tag_test',0x7d002,'68f8a2c100','push32',0xabafc0,0xabbbc0),
    '59a78f2c96034d7ceb5d710505b2b36813aa141fc81a083e3f952973dbce4602':
        Build('halo3','tag_test',0x958660,'488d81380d0000c3','rax64',0x157a5c0,0x157b7c0),
    '0830110923897f72853585db3970d367f85a01aecc7f79be430a864aedbe6896':
        Build('halo3','tag_play',0x9594f0,'488d81380d0000c3','rax64',0xf46700,0xf47300),
    '354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d':
        Build('halo3odst','tag_test',0x9ba227,'488d97680e0000','rdx64',0x16467c0,0x1647bc0,
              ((0x9bafc0,'488d96680e0000'),)),
    '939d481ef50f3f85e561f99007abba877cca13bcc9dbcf53004d34d28a0dc521':
        Build('halo3odst','tag_play',0x9b74fb,'488d97680e0000','rdx64',0x161b1c0,0x161c3c0,
              ((0x9b8266,'488d96680e0000'),)),
    'b7468db9fd160b035c329540ee0b0d47bcf609e1ba6e85ae4f204b70661113a6':
        Build('halo4','tag_test',0x945997,'498d97480c0000','rdx64',0x21e23c0,0x21e33c0),
    'b796a1249004ad1c1a7b1e482a4a92c57f4c6e342e1d769dbb25f69ebc6709a8':
        Build('halo4','tag_play',0x8124c5,'498d97480c0000','rdx64',0x1c6ffc0,0x1c70fc0),
    'dfb6c46be223bb13bc7daaf294c2063bf240c8200d7c4f59d6f9e7a67a204a47':
        Build('halo2a','tag_test',0x943904,'498d9424480c0000','rdx64',0x21e39c0,0x21e47c0),
    'cbacb4f6c5e91948f3eeb16b1422931470221eb16de4670a8f8578015bbb465b':
        Build('halo2a','tag_play',0x812915,'498d95480c0000','rdx64',0x1c753c0,0x1c75fc0),
}


def patch_records(path, game, tool, gamertag, *, data=None):
    # Use the common network-safe alphabet even when an older title's local UI
    # accepts additional characters. A name must round-trip through game data.
    if not isinstance(gamertag,str) or not gamertag.strip() or len(gamertag)>15 or any(
            not (c.isascii() and (c.isalnum() or c in ' ()')) for c in gamertag):
        raise ValueError('Gamertags may use up to 15 letters, numbers, spaces, or parentheses')
    data=Path(path).read_bytes() if data is None else data
    build=BUILDS.get(hashlib.sha256(data).hexdigest())
    if build is None or (build.game,build.tool)!=(game,tool):
        raise ValueError('Saved gamertags are unavailable for this editing-kit build')
    original=bytes.fromhex(build.original)
    if data[build.site:build.site+len(original)]!=original or data[build.data:build.data+64]!=bytes(64):
        raise ValueError('Player-name instructions differ from the verified build')
    if build.kind=='eax32':
        replacement=(b'\xb8'+struct.pack('<I',0x400000+build.data_rva)+b'\xc3').ljust(len(original),b'\x90')
    elif build.kind=='push32':replacement=b'\x68'+struct.pack('<I',0x400000+build.data_rva)
    else:
        opcode=b'\x48\x8d\x05' if build.kind=='rax64' else b'\x48\x8d\x15'
        replacement=opcode+struct.pack('<i',build.data_rva-(build.site+0xc00+7))
        if build.kind=='rax64':replacement+=b'\xc3'
        replacement=replacement.ljust(len(original),b'\x90')
    name=(gamertag+'\0').encode('utf-16le').ljust(64,b'\0')
    records=[(build.data,name,bytes(64)),(build.site,replacement,original)]
    for site,expected in build.extra_sites:
        old=bytes.fromhex(expected)
        if data[site:site+len(old)]!=old:
            raise ValueError('Player-name instructions differ from the verified build')
        code=b'\x48\x8d\x15'+struct.pack('<i',build.data_rva-(site+0xc00+7))
        records.append((site,code,old))
    if game=='halo1':
        # CE also builds standalone player settings from the profile's own
        # name, rather than the platform getter. Initialize both sources.
        site=0x466e3d;old=bytes.fromhex('6689861a010000');padding=0x624b00;capacity=96
        if data[site:site+len(old)]!=old or data[padding:padding+capacity]!=bytes(capacity):
            raise ValueError('Player-name instructions differ from the verified build')
        code=bytearray(old)
        for offset in range(0,32,4):
            code+=bytes((0xc7,0x46,offset+2))+name[offset:offset+4]
        code+=b'\xe9'+struct.pack('<i',site+len(old)-(padding+len(code)+5))
        records.extend(((padding,bytes(code).ljust(capacity,b'\x90'),bytes(capacity)),
                        (site,b'\xe9'+struct.pack('<i',padding-(site+5))+b'\x90'*2,old)))
    return records
