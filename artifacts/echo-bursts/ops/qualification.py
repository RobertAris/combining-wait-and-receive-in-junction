"""Select common direct scouts and rates using the prespecified physical delivery checks."""
from fractions import Fraction

SHAPES = {"spaced","across8","one8","across32"}
LOW = 16000

def window_rate(score,key):
    n=score[key]
    assert type(n) is int and 0<=n<=score["scheduled"]
    return Fraction(n*10**9,score["cut_ns"]-score["epoch_ns"])

def eligibility(score,cohort,transport_ok):
    if cohort not in ("linux","direct"):
        raise ValueError("Qualification is restricted to Linux reserve or matched direct")
    if not transport_ok or not score.get("started") or not score.get("scheduled"):
        return False
    n=score["scheduled"]
    if score["validated"]!=n or 100*score["wall_sends"]<99*n:
        return False
    if cohort=="linux":
        return 100*score["wall_replies"]>=99*n and 100*score["wall_first_attempts"]>=99*n
    return 100*score["wall_replies"]>=99*score["wall_sends"]

def realized_ceiling(by_shape):
    """Pass the four verified Linux records at one common commanded point and payload."""
    if set(by_shape)!=SHAPES:
        raise ValueError("Incomplete four-shape Linux reserve block")
    if not all(eligibility(score,"linux",ok) for score,ok in by_shape.values()):
        return None
    minimum=min(window_rate(score,key) for score,_ in by_shape.values() for key in ("wall_sends","wall_replies"))
    return 1000*int((minimum*4/5)//1000)

def direct_ladder(ceiling):
    if ceiling is None:return []
    return sorted({1000*(num*ceiling//(100*1000)) for num in (50,75,90,100)
                   if 1000*(num*ceiling//(100*1000))>LOW})

def reference_ladder(size):
    top={64:800000,4096:400000}[size]
    r=top
    for _ in range(3):
        yield r
        r=1000*(4*r//5000)
    yield 20000

def midpoint(lower,adverse):
    if adverse<=lower:
        raise ValueError("adverse offer must exceed a sustained offer")
    candidate=1000*((lower+adverse)//2000)
    return candidate if lower<candidate<adverse else None

if __name__=="__main__":
    assert list(reference_ladder(64))==[800000,640000,512000,20000]
    assert list(reference_ladder(4096))==[400000,320000,256000,20000]
    s=dict(started=True,scheduled=4000000,validated=4000000,wall_first_attempts=3999000,
           wall_sends=3998000,wall_replies=3960000,epoch_ns=1000,cut_ns=5000001000)
    assert eligibility(s,"linux",True)
    assert realized_ceiling({k:(s,True) for k in SHAPES})==633000
    assert direct_ladder(633000)==[316000,474000,569000,633000]
    assert not eligibility(dict(s,wall_sends=3959999),"linux",True)
    assert not eligibility(dict(s,validated=3999999),"direct",True)
    assert midpoint(16000,31000)==23000
    print("Exact reserve, eligibility and rate ladder checks passed")
