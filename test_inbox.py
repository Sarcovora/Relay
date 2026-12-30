import tempfile, unittest
import inbox, relay

OWNER='123456789012345678'
URL='https://www.instagram.com/reel/Test_1/'
def dm(content=URL, **kw):
    return {'author':{'id':OWNER},'channel_id':'22','id':'33','channel_type':1,'content':content,**kw}

class ParseDM(unittest.TestCase):
    def ok(self, content, note=''):
        self.assertEqual(inbox.parse_dm(dm(content),OWNER),{'url':URL,'note':note})
    def test_extracts(self):
        self.ok(URL)
        self.ok(f'<{URL}>')
        self.ok(f'try this: {URL}?igsh=private. for cue','try this: for cue')
        self.ok(f'worth it? (<{URL}>)!','worth it?')
        self.ok('https://instagram.com/reel/Test_1, llama.cpp/mlx idea <3','llama.cpp/mlx idea <3')
        for end in '.,!?;:)':self.ok(URL+end)
    def test_capture_accepts_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=relay.open_db(tmp+'/db.sqlite'); self.addCleanup(db.close)
            saved=relay.capture(db,**inbox.parse_dm(dm(f'lighting {URL}'),OWNER))
        self.assertEqual((saved['url'],saved['note']),(URL,'lighting'))
    def test_ignored(self):
        cases=[{'author':a} for a in (None,{},{'id':None},{'id':int(OWNER)},{'id':'999'},{'id':'x'},
            {'id':OWNER,'bot':True},{'id':OWNER,'bot':'no'},{'id':OWNER,'system':True})]
        cases+=[{'channel_type':t} for t in (None,0,3,True,'1',1.0)]
        cases+=[{'guild_id':'5'},{'guild_id':''},{'webhook_id':'5'},{'type':7},{'type':None},{'type':False}]
        for kw in cases:
            with self.subTest(kw):self.assertIsNone(inbox.parse_dm(dm(**kw),OWNER))
        missing=dm();del missing['channel_type'];self.assertIsNone(inbox.parse_dm(missing,OWNER))
        for event in (None,[],'x'):self.assertIsNone(inbox.parse_dm(event,OWNER))
    def test_invalid_owner(self):
        for owner in (None,'','x',int(OWNER),OWNER+'\n','١٢٣'):
            with self.subTest(owner):self.assertIsNone(inbox.parse_dm(dm(author={'id':owner}),owner))
    def test_unauthorized_never_raises(self):
        self.assertIsNone(inbox.parse_dm(dm(None,author={'id':'999'}),OWNER))
    def test_reply_allowed(self):
        self.assertEqual(inbox.parse_dm(dm(type=19),OWNER)['url'],URL)
    def test_malformed(self):
        bad=[None,'','just text','http://www.instagram.com/reel/x/','https://evil.com/reel/x/',
            'https://www.instagram.com/someone/',f'{URL} {URL}',f'{URL} https://evil.com',f'{URL}?u=https://evil.com',
            f'{URL} www.evil.com',f'{URL} evil.com',f'{URL} evil.xyz/a',f'{URL} http:/\u200b/evil',
            f'{URL} @everyone',f'{URL} <@123>',f'{URL} <@&123>',f'{URL} <#123>',
            URL+' '+'x'*501,URL+' '*2000]
        for content in bad:
            with self.subTest(content),self.assertRaises(ValueError):inbox.parse_dm(dm(content),OWNER)
        for kw in ({'id':None},{'id':3},{'channel_id':''}):
            with self.subTest(kw),self.assertRaises(ValueError):inbox.parse_dm(dm(**kw),OWNER)
if __name__=='__main__':unittest.main()
