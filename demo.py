"""Explicitly synthetic examples; temporary storage only, no network or real captures."""
import relay


def demo():
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as tmp:
        db=relay.open_db(Path(tmp)/'fictional.sqlite3')
        try:
            base='https://www.instagram.com/reel/fixture{}/'
            print('DEMO — fictional inputs in a disposable database')
            pending=relay.capture(db,base.format(1)+'?igsh=tracking')
            print('Before caption:',pending['state'])
            ready=relay.capture(db,base.format(1),text='Benchmark a local LLM for Cue. Measure latency.')
            print('Same ID after caption:',pending['id']==ready['id'])
            print('Draft:',ready['outcome'])
            relay.capture(db,base.format(2),note='Build a portfolio case study about Cue for interviews.')
            relay.capture(db,base.format(3),text='Portrait photography with soft lighting')
            relay.capture(db,base.format(4),text='Cinematography lighting with a single softbox')
            print(relay.digest_for(db,7))
        finally:db.close()

if __name__=='__main__':demo()
