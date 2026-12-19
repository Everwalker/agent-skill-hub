from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import provision_runtime as runtime

from provision_runtime import provision,update

def git(root,*args):
    return subprocess.run(["git","-C",str(root),*args],check=True,capture_output=True,text=True).stdout.strip()

class ProvisionTests(unittest.TestCase):
    def test_legacy_manifest_and_failed_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest=Path(tmp).resolve()/"runtime"
            (dest/".git").mkdir(parents=True)
            (dest/"private").write_text("untouched")
            files={"provision_runtime.py":b'PROGRAMS=("auto_learn.py","provision_runtime.py")',
                   "auto_learn.py":b"new"}
            def fixture(root,op,*args,check=True):
                data={"symbolic-ref":b"main","rev-parse":b"abc",
                      "ls-tree":("\0".join(files)+"\0").encode()}.get(op,b"")
                if op=="show":
                    name=args[0].split(":")[1]
                    if name not in files:
                        if check:
                            raise subprocess.CalledProcessError(128,op)
                        return subprocess.CompletedProcess(op,128,b"")
                    data=files[name]
                return subprocess.CompletedProcess(op,0,data)
            with patch.object(runtime,"git",side_effect=fixture):
                self.assertIn("auto_learn.py",update(dest.parent/"src",dest,"old"))
                inventory=files["provision_runtime.py"]
                files["provision_runtime.py"]=b'PROGRAMS=("provision_runtime.py","task_assist.py")'
                with self.assertRaisesRegex(ValueError,"task_assist"):
                    update(dest.parent/"src",dest,"broken")
                files["provision_runtime.py"]=inventory
                files["auto_learn.py"]=b"import experience_triage as triage"
                with self.assertRaisesRegex(ValueError,"experience_triage"):
                    update(dest.parent/"src",dest,"broken")
                files["experience_triage.py"]=b"# dependency"
                self.assertIn("experience_triage.py",update(dest.parent/"src",dest,"old"))
                del files["auto_learn.py"]
                with self.assertRaises((ValueError,subprocess.CalledProcessError)):
                    update(dest.parent/"src",dest,"old")
                self.assertFalse((dest/"provision_runtime.py").exists())
                self.assertEqual((dest/"private").read_text(),"untouched")

    def test_isolated_runtime_has_no_remote_and_upgrade_preserves_private_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp).resolve()
            source=base/"source"
            source.mkdir()
            dest=base/"runtime"
            git(source,"init","-qb","main")
            git(source,"config","user.name","Fixture")
            git(source,"config","user.email","fixture@example.invalid")
            (source/"auto_learn.py").write_text("v1=True\n")
            git(source,"add",".")
            git(source,"commit","-qm","version one")
            first=git(source,"rev-parse","HEAD")
            self.assertIn("create",provision(source,dest,first))
            self.assertFalse(dest.exists())
            provision(source,dest,first,True)
            self.assertEqual(git(dest,"remote"),"")
            (dest/"private-receipt").write_text("runtime only")
            git(dest,"add","private-receipt")
            git(dest,"commit","-qm","runtime output")
            (source/"auto_learn.py").write_text("v2=True\n")
            (source/"private-receipt").write_text("must not replace runtime")
            git(source,"add",".")
            git(source,"commit","-qm","version two")
            second=git(source,"rev-parse","HEAD")
            update(source,dest,second,True)
            self.assertEqual((dest/"auto_learn.py").read_text(),"v2=True\n")
            self.assertEqual((dest/"private-receipt").read_text(),"runtime only")
            git(source,"branch","-m","candidate")
            git(source,"tag","fixture-v2",second)
            other=base/"other"
            provision(source,other,"fixture-v2",True)
            self.assertEqual(git(other,"branch","--show-current"),"main")
            self.assertEqual(git(other,"rev-parse","HEAD"),second)
            self.assertEqual(git(other,"remote"),"")
