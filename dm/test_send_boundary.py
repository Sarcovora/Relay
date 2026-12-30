import unittest,ast
from pathlib import Path

class SendPolicy(unittest.TestCase):
    def test_bypass(self):
        for code in ('send(data)','await channel.send(x)','bot.send_message(x)','msg.reply(x)', 'def f():\n    send(x)'):
            self.assertTrue(violations('nested/example.py',code))
        self.assertFalse(violations('receipts.py','send_text(x, send)'))
        self.assertTrue(violations('outbound.py','def bypass(): send(data)'))
    def test_tree(self):
        root=Path(__file__).parent
        files=[p for p in root.rglob('*.py') if not p.name.startswith('test_') and not any(x.startswith('.') for x in p.relative_to(root).parts)]
        self.assertTrue({'receipts.py','outbound.py'}<={p.name for p in files})
        self.assertEqual([hit for p in files for hit in violations(p.relative_to(root).as_posix(),p.read_text())],[])


def violations(path,source):
    tree=ast.parse(source,filename=path)
    allowed={stmt.value for fn in tree.body if isinstance(fn,ast.FunctionDef) and fn.name=='send_text' and path=='outbound.py'
             for loop in fn.body if isinstance(loop,ast.For) for stmt in loop.body if isinstance(stmt,ast.Expr)}
    for_call=[]
    for node in ast.walk(tree):
        if not isinstance(node,ast.Call): continue
        target=node.func
        name=getattr(target,'id',getattr(target,'attr',None))
        if name in ('send','send_message','reply') and not (node in allowed and isinstance(target,ast.Name) and name=='send'):
            for_call.append((path,node.lineno,name))
    return for_call
