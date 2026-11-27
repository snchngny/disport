import hashlib
import pytest
from disport.standalone import StandaloneBackend
from disport.backend import Failure
from disport.protocol.identity import Identity,read_settings,save_settings


def test_macos_qt_domain_path_migrates_private_identity_and_keeps_backup(tmp_path):
 b=StandaloneBackend(project_root=tmp_path,platform='darwin')
 legacy=b._viewer_directory()/'Moonlight Game Streaming Project/Moonlight.ini'
 old=Identity(legacy)
 native=b._viewer_directory()/'moonlight-stream.com/Moonlight.ini'
 Identity(native);native_before=native.read_bytes()
 path=b._viewer_settings()
 assert path==native
 assert Identity(native).cert_pem==old.cert_pem
 assert Identity(native).key_pem==old.key_pem
 assert (b.store.directory/'migration/native-unpaired-profile.ini').read_bytes()==native_before
 assert b._viewer_settings()==native


def test_macos_does_not_replace_already_trusted_native_profile(tmp_path):
 b=StandaloneBackend(project_root=tmp_path,platform='darwin')
 legacy=b._viewer_directory()/'Moonlight Game Streaming Project/Moonlight.ini';Identity(legacy)
 native=b._viewer_directory()/'moonlight-stream.com/Moonlight.ini';Identity(native)
 p=read_settings(native);p['hosts']={'size':'1','1\\srvcert':'existing trusted fixture'};save_settings(native,p)
 before=native.read_bytes()
 with pytest.raises(Failure) as e:b._viewer_settings()
 assert e.value.code=='profile-migration-conflict'
 assert native.read_bytes()==before


def test_fresh_macos_profile_uses_domain_without_legacy_generation(tmp_path):
 b=StandaloneBackend(project_root=tmp_path,platform='darwin')
 assert b._viewer_settings()==b._viewer_directory()/'moonlight-stream.com/Moonlight.ini'
 assert not b._viewer_settings().exists()
