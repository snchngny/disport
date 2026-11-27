import pytest
from disport.backend import Failure
from disport.cli import parse
from disport.standalone import StandaloneBackend,write_json

@pytest.mark.parametrize('value,expected',[('192.0.2.1','192.0.2.1:53989'),('host.local','host.local:53989'),('[::1]','[::1]:53989'),('192.0.2.1:54089','192.0.2.1:54089')])
def test_pair_and_viewer_use_same_default_port(tmp_path,value,expected):
 b=StandaloneBackend(project_root=tmp_path)
 assert b.target(value)==expected


def test_missing_selected_screen_does_not_fall_back_to_another(tmp_path,monkeypatch):
 b=StandaloneBackend(project_root=tmp_path,platform='win32')
 monkeypatch.setattr(b,'displays',lambda:[{'id':r'win:\\.\DISPLAY1','primary':True}])
 write_json(b.store.directory/'display-settings.json',{'id':r'win:\\.\DISPLAY4'})
 with pytest.raises(Failure) as e:b.selected_display()
 assert e.value.code=='display-unavailable'


def test_display_selection_changes_only_private_setting(tmp_path,monkeypatch):
 b=StandaloneBackend(project_root=tmp_path,platform='darwin')
 monkeypatch.setattr(b,'displays',lambda:[{'id':'mac:42','primary':True}])
 r=b.execute(parse(['displays','select','mac:42']))
 assert r=={'selected':'mac:42','os_mode_changed':False}
 assert b.selected_display()['id']=='mac:42'
 with pytest.raises(Failure):b.execute(parse(['displays','select','mac:999']))
 assert b.selected_display()['id']=='mac:42'

def test_disconnected_selection_still_allows_listing_replacement(tmp_path,monkeypatch):
 b=StandaloneBackend(project_root=tmp_path,platform='darwin')
 choices=[{'id':'mac:42','primary':True}]
 monkeypatch.setattr(b,'displays',lambda:choices)
 write_json(b.store.directory/'display-settings.json',{'id':'mac:99'})
 r=b.execute(parse(['displays','list']))
 assert r['displays']==choices and r['selection'] is None
 assert r['selection_error']=='display-unavailable'
