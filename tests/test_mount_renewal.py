import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent_manage.adapters.openclaw import agent_hooks, site_mount as mount
from agent_manage.core.agent_installations import InstallationStore
from agent_manage.core.instance_profiles import InstanceProfileStore


class MountRenewalTests(unittest.TestCase):
    def test_host_offers_only_current_site_for_same_native_binding_generation_and_package(self):
        with tempfile.TemporaryDirectory() as temp:
            db = InstallationStore(InstanceProfileStore(Path(temp)))
            def add(job, digest, gen, native="demo"):
                db.accept("alpha", job, "binding", digest, "/demo/", dispatch=(gen, native, ("install.sh",)))
            digest, gen = "a" * 64, "b" * 64
            add("first", digest, gen)
            self.assertIsNone(db.reusable_mount_from("alpha", "first"))
            for before, after, args in [("waitingForRuntime","dispatching",{"thread_id":"thread"}),
                                       ("dispatching","running",{"run_id":"run"}), ("running","verifying",{}),
                                       ("verifying","installed",{"website_verified":True})]:
                db.advance("alpha","first",before,after,**args)
            for n, (pkg, generation, native, expected) in enumerate([
                    ("c"*64, gen,"demo",None), (digest,"d"*64,"demo",None),
                    (digest,gen,"other",None), (digest,gen,"demo","first")]):
                job = "next-" + str(n)
                add(job, pkg, generation, native)
                self.assertEqual(db.reusable_mount_from("alpha",job), expected)
                db.advance("alpha",job,"waitingForRuntime","failed")

    def test_completed_hook_renews_only_unchanged_owned_mount_without_replaying(self):
        with tempfile.TemporaryDirectory() as temp:
            home=Path(temp); root=home/".openclaw"; ws=root/"data/demo"; ws.mkdir(parents=True)
            cfg=root/"openclaw.json"; cfg.write_text("{}")
            digest="a"*64; agent="demo"; prefix="/demo/"
            live=root/"nginx/nginx.conf"; live.parent.mkdir()
            live.write_text("events {} http { server { location / { return 404; } } }")
            package=root/"agent-manage/agents/demo.json"; package.parent.mkdir(parents=True)
            metadata={"agent_name":agent,"config_path":str(cfg),"workspace":str(ws),"archive_sha256":digest}
            package.write_text(json.dumps(metadata))
            mount.assign(cfg,agent,ws,prefix,package_digest=digest)
            credential = "private-fixture-credential"
            token=ws/"key"; token.write_text(credential); token.chmod(0o600)
            args=SimpleNamespace(port=4401,prefix=prefix,agent=agent,installation="old",
                                 token_header="X-App-Proxy-Token",token_file="key")
            (ws/"install.sh").write_text("echo install >> calls")
            (ws/"start.sh").write_text("echo start >> calls")
            before={"outsideRoutes":mount.route_stamp(live.read_text(),prefix)}
            with patch.object(Path,"home",return_value=home),patch.object(Path,"cwd",return_value=ws), \
                 patch.object(mount,"NGINX_CONFIG_PATH",live),patch.object(mount,"PUBLIC_ROOT",root/"public"), \
                 patch.object(mount.os,"geteuid",return_value=os.stat(token).st_uid or 1000), \
                 patch.object(mount,"_active_nginx",return_value=True),patch.object(mount,"_owned_listener",return_value=True) as listener, \
                 patch.object(mount,"validate_nginx_config"),patch.object(mount,"_nginx_command"):
                if os.stat(token).st_uid==0:
                    os.chown(token,1000,-1)
                mount.apply_mount(args,before,str(live))
                mount.assign(cfg,agent,ws,prefix,package_digest=digest,reinstall=True)
                original=live.read_bytes()
                def invoke():
                    return agent_hooks.run_hook(cfg,agent,ws,"install",installation_id="next")["mountRecheck"]
                def check(status):
                    self.assertEqual(invoke()["code"],status)
                    self.assertEqual(json.loads(mount._mount_receipt(cfg,agent).read_bytes())[-1],"old")
                package.write_text(json.dumps({**metadata,"archive_sha256":"b"*64}))
                check("INSTALL_MOUNT_RELEASE_MISMATCH")
                package.write_text(json.dumps(metadata))
                options = mount._mount_options(cfg,agent)
                saved = options.read_bytes()
                self.assertNotIn(credential.encode(), saved)
                options.unlink()
                check("INSTALL_MOUNT_OPTIONS_UNKNOWN")
                options.write_bytes(saved)
                listener.return_value=False
                check("INSTALL_MOUNT_LISTENER_MISMATCH")
                listener.return_value=True
                token.write_text("b"*24)
                check("INSTALL_MOUNT_CONFIG_MISMATCH")
                token.write_text(credential)
                with patch.object(mount,"_active_nginx",return_value=False):
                    check("INSTALL_MOUNT_INGRESS_UNAVAILABLE")
                live.write_bytes(original.replace(b"proxy_buffering off",b"proxy_buffering on"))
                check("INSTALL_MOUNT_CONFIG_MISMATCH")
                live.write_bytes(original)
                self.assertEqual(invoke()["state"],"confirmed")
                self.assertEqual(invoke()["state"],"confirmed")
                self.assertEqual((ws/"calls").read_text(),"install\nstart\n")
                self.assertEqual(live.read_bytes(),original)
                self.assertEqual(mount.site_source(cfg,root/"public",agent,prefix,"next",str(ws)),"current-managed-proxy")
