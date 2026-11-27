import pytest
from disport.standalone import StandaloneBackend

@pytest.mark.parametrize('os_version,machine,expected',[('11.7.11','x86_64','software'),('12.7.6','x86_64','auto'),('11.7','arm64','auto')])
def test_legacy_encoder_policy_is_limited_to_intel_big_sur(tmp_path,monkeypatch,os_version,machine,expected):
 monkeypatch.setattr('disport.standalone.platform_info.mac_ver',lambda:(os_version,(),''))
 monkeypatch.setattr('disport.standalone.platform_info.machine',lambda:machine)
 assert StandaloneBackend(project_root=tmp_path,platform='darwin').encoder_policy()['encoder']==expected
 assert StandaloneBackend(project_root=tmp_path,platform='win32').encoder_policy()['encoder']=='auto'
