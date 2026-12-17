from decimal import Decimal
import random
from math import ceil
def gaps_and_duplicates(rows, number_key, group_key=None):
    groups={}
    for row in rows:
        group=str(row.get(group_key,"")) if group_key else "ALL"
        try: groups.setdefault(group,[]).append((int(str(row.get(number_key,""))),row))
        except ValueError: pass
    gaps=[]; duplicates=[]
    for group,items in groups.items():
        seen={}; numbers=sorted(n for n,_ in items)
        for n,row in items: seen.setdefault(n,[]).append(row)
        for n,rs in seen.items():
            if len(rs)>1: duplicates.extend(rs)
        for a,b in zip(numbers,numbers[1:]):
            if b>a+1: gaps.append({"group":group,"from":a+1,"to":b-1})
    return gaps,duplicates
def random_sample(rows, sample_size=60, seed=20260101):
    rng=random.Random(int(seed)); return rng.sample(list(rows),min(int(sample_size),len(rows)))
def mus_sample(rows, amount_key, confidence=.95, minimum=60, seed=20260101):
    weighted=[]
    for row in rows:
        try: weight=abs(Decimal(str(row.get(amount_key,"0")).replace(",","")))
        except Exception: weight=Decimal(0)
        if weight>0: weighted.append((row,weight))
    population=sum((w for _,w in weighted),Decimal(0)); size=max(int(minimum),ceil((1/(1-float(confidence)))))
    if not population:return []
    rng=random.Random(int(seed)); interval=population/Decimal(size); start=Decimal(str(rng.random()))*interval; picks=[]; cumulative=Decimal(0); target=start
    for row,weight in weighted:
        cumulative+=weight
        while target<=cumulative and len(picks)<size: picks.append(row); target+=interval
    return picks
