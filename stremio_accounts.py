"""Display-only grouping for saved Stremio playlists; stored keys/tokens unchanged."""
import re
import unicodedata

_OWN = re.compile(r"\s*[（(]([A-Za-z][A-Za-z0-9_.-]{1,31})[）)]\s*$")
_SUFFIX = re.compile(r"\s*·\s*(Season\s+(\d+)|(?:Resume\s+)?S(\d+)E(\d+))\s*$",re.I)
_NON_OWNER = {"dub","sub","uncut","extended","pilot","anime","classic","remastered"}

def _key(s):
    return " ".join(unicodedata.normalize("NFKC",s).casefold().split())

def _parse(title):
    rendered=title.replace("－","-")
    match=_OWN.search(rendered)
    owner=""
    if match and _key(match[1]) not in _NON_OWNER:
        owner=match[1]
        rendered=rendered[:match.start()].strip()
    suffix=_SUFFIX.search(rendered)
    label,order="Full playlist",(-1,0,0)
    if suffix:
        rendered=rendered[:suffix.start()].strip()
        if suffix[2]:
            order=(int(suffix[2]),0,0)
            label=f"Season {suffix[2]}"
        else:
            s,e=int(suffix[3]),int(suffix[4])
            label=f"{'Resume ' if suffix[1].lower().startswith('resume') else ''}S{s}E{e}"
            order=(s,e,1 if label.startswith("Resume ") else 0)
    return rendered.strip() or "Untitled playlist",owner,label,order

def grouped(rows, scope=None):
    parsed=[(key,row,*_parse(row["title"])) for key,row in rows.items()]
    out={}
    for key,row,title,owner,label,number in parsed:
        bucket="goonflix" if _key(owner)=="goonflix" else "personal"
        if scope is not None and scope!=bucket:continue
        normalized=_key(owner) if owner else ""
        group=(bucket,normalized,_key(title))
        person=owner or "Unknown account"
        display=title if bucket=="goonflix" else f"{title[:100]} · {person}"
        show=out.setdefault(group,{"title":title,"label":display,"account":person,"seasons":{}})
        show["seasons"][key]=dict(row,label=label,number=number)
    return dict(sorted(out.items(),key=lambda item:(item[0][0],not bool(item[0][1]),item[0][1],item[0][2])))

def needs_variant(show):
    options=show["seasons"]
    return len(options)>1 or next(iter(options.values()))["number"][0]>=0
