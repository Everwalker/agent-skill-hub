from pathlib import Path
import subprocess
import tempfile
import unittest

from provision_runtime import provision,update

def git(root,*args):
    return subprocess.run(["git","-C",str(root),*args],check=True,capture_output=True,text=True).stdout.strip()

class ProvisionTests(unittest.TestCase):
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
