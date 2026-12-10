import hashlib,json,pathlib,tempfile,unittest
import antigravity_trial_receipt as a

class AntigravityTrialReceiptTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=pathlib.Path(self.tmp.name).resolve()
        self.skill=self.root/"installed/SKILL.md";self.skill.parent.mkdir()
        self.skill.write_text("managed fixture skill")
        self.source=self.root/"manifest.json";self.source.write_text('{"count":12}')
        self.result=self.root/"result.json";self.result.write_text('{"verified":true}')
        self.proof=self.root/"proof.jsonl"
        self.session="ec33ebf9-0cba-4100-8142-c61503f6c587"
        self.scope={"conversation":self.session,"workspace":str(self.root),"installed":str(self.skill),
                    "input":"manifest.json","result":"result.json","tag":"skill-learned-audit-1.0.0"}
    def event(self,kind,**fields):
        return {"hookEventName":kind,"conversationId":self.session,"cwd":str(self.root),
                "workspacePaths":[str(self.root)],**fields}
    def read(self,path,idx,**extra):
        return self.event("PostToolUse",stepIdx=idx,
            toolCall={"id":"call-"+str(idx),"name":"read_file","args":{"Path":str(path)}},**extra)
    def add(self,ev):
        return a.capture(self.scope,self.proof,ev)
    def complete(self):
        self.add(self.event("SessionStart"))
        self.add(self.read(self.skill,1))
        self.add(self.read(self.source,2))
        self.add(self.event("Stop",terminationReason="NO_TOOL_CALL",fullyIdle=True,executionNum=0))
    def test_observed_sequence_binds_files_and_session(self):
        self.complete()
        r=a.verify(self.root,"proof.jsonl",self.skill,{"verified":True},
            self.session,"skill-learned-audit-1.0.0","manifest.json","result.json")
        self.assertTrue(r["passed"])
        self.result.write_text('{"verified":false}')
        self.assertFalse(a.verify(self.root,"proof.jsonl",self.skill,{"verified":True},
            self.session,"skill-learned-audit-1.0.0","manifest.json","result.json")["passed"])
    def test_failed_read_and_bad_scope_do_not_count(self):
        self.add(self.event("SessionStart"))
        self.assertFalse(self.add(self.read(self.skill,1,error="could not read")))
        self.assertFalse(self.add(dict(self.read(self.skill,1),conversationId="other")))
        self.add(self.read(self.source,2))
        self.add(self.event("Stop",terminationReason="NO_TOOL_CALL",fullyIdle=True,executionNum=0))
        self.assertFalse(a.verify(self.root,"proof.jsonl",self.skill,{"verified":True},
            self.session,"skill-learned-audit-1.0.0","manifest.json","result.json")["passed"])
    def test_first_invocation_pins_only_the_expected_fresh_session(self):
        nonce="a"*32
        config=dict(self.scope,conversation=None,bind_nonce=nonce)
        ignored,_=a.bind_first(config,self.proof,self.event("PreInvocation",lastUserInput="no marker"))
        self.assertIsNone(ignored)
        bound,event=a.bind_first(config,self.proof,self.event("PreInvocation",lastUserInput="[trial:"+nonce+"]"))
        self.assertEqual(bound["conversation"],self.session)
        self.assertEqual(event["hookEventName"],"SessionStart")
        ignored,_=a.bind_first(config,self.proof,dict(self.read(self.skill,1),conversationId="ff33ebf9-0cba-4100-8142-c61503f6c587"))
        self.assertIsNone(ignored)
