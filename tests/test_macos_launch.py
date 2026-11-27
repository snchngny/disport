import plistlib,sys
from types import SimpleNamespace

import pytest
from disport import macos
from disport.backend import Failure
from disport.standalone import StandaloneBackend


def test_media_diagnostic_classifies_without_exposing_log_secrets(tmp_path):
 b=StandaloneBackend(project_root=tmp_path)
 log=b.store.directory/'host-state/sunshine.log';log.parent.mkdir(parents=True)
 log.write_text('PIN=synthetic-private\nError: No screen capture permission!\nCannot create compression session: -12902\nUnable to find display or encoder')
 r=b.media_diagnostics()
 assert set(r['issues'])=={'screen_permission_missing','hardware_encoder_unavailable','encoder_initialization_failed'}
 assert not r['video_verified']
 assert 'synthetic-private' not in str(r)
 assert 'PIN=' not in str(r)


def test_media_diagnostic_is_bounded_and_does_not_infer_success(tmp_path):
 b=StandaloneBackend(project_root=tmp_path)
 assert b.media_diagnostics()=={'log_available':False,'issues':[],'video_verified':False}
 log=b.store.directory/'host-state/sunshine.log';log.parent.mkdir(parents=True)
 log.write_bytes(b'No screen capture permission!'+b'x'*140000)
 r=b.media_diagnostics()
 assert r['scan_bytes']==131072 and r['issues']==[] and not r['video_verified']


def make_bundle(tmp_path):
 bundle=tmp_path/'Sunshine.app';binary=bundle/'Contents/MacOS/Sunshine'
 binary.parent.mkdir(parents=True);binary.write_bytes(b'fixture')
 (bundle/'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleExecutable':'Sunshine'}))
 return bundle,binary


def test_launch_services_returns_exact_pid_without_search_or_binary_spawn(tmp_path,monkeypatch):
 bundle,binary=make_bundle(tmp_path);config=tmp_path/'own.conf';calls=[]
 process=SimpleNamespace(exe=lambda:str(binary),cmdline=lambda:[str(binary),str(config)])
 monkeypatch.setattr(macos.psutil,'Process',lambda pid:process)
 def launch(url,options,configuration,error):
  calls.append((url,options,configuration));return SimpleNamespace(processIdentifier=lambda:123),None
 monkeypatch.setitem(sys.modules,'AppKit',SimpleNamespace(NSWorkspace=SimpleNamespace(sharedWorkspace=lambda:SimpleNamespace(launchApplicationAtURL_options_configuration_error_=launch)),NSWorkspaceLaunchNewInstance=1,NSWorkspaceLaunchWithoutActivation=2,NSWorkspaceLaunchConfigurationArguments='arguments',NSWorkspaceLaunchConfigurationEnvironment='environment'))
 monkeypatch.setitem(sys.modules,'Foundation',SimpleNamespace(NSURL=SimpleNamespace(fileURLWithPath_=lambda p:p)))
 child=macos.launch_host(binary,config,{'OWN_STATE':'fixture'})
 assert child.pid==123
 assert calls==[(str(bundle),3,{'arguments':[str(config)],'environment':{'OWN_STATE':'fixture'}})]


def test_invalid_bundle_never_calls_workspace(tmp_path):
 bundle,binary=make_bundle(tmp_path)
 (bundle/'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleExecutable':'Other'}))
 with pytest.raises(Failure) as e:macos.launch_host(binary,tmp_path/'own.conf',{})
 assert e.value.code=='invalid-runtime'
