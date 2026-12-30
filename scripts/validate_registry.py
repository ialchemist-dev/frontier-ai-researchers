"""Validate factual resource metadata and deterministic human-readable directory."""
import argparse
import collections
import datetime
import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
REG = ROOT / 'registry/people.json'
DOC = ROOT / 'PEOPLE.md'
FIELDS = {'name', 'company', 'employment_status', 'source_type', 'writing_url', 'rss_url',
          'employment_evidence_url', 'employment_evidence_date', 'writing_evidence_url', 'checked_at'}
FIELDS.remove('checked_at'); FIELDS.add('checked_on')

def require(cond, msg):
    if not cond:
        raise ValueError(msg)

def check_url(url):
    require(isinstance(url, str) and url and not re.search(r'[\s<>]|vertexaisearch|localhost', url, re.I), 'Invalid URL')
    u = urlsplit(url)
    require(u.scheme in ('http', 'https') and u.hostname and '.' in u.hostname and not u.username and not u.password, 'Invalid public URL')
    require(not re.search(r'(?:[?&])(token|key|password|secret|auth)=', url, re.I), 'Potential credential in URL')

def validate(data):
    people = data['people']
    names, sites, feeds = set(), set(), set()
    counts = collections.defaultdict(lambda: {'people': 0, 'rss': 0})
    datetime.date.fromisoformat(data['snapshot_date'])
    for p in people:
        require(set(p) == FIELDS, 'Unexpected public fields')
        require(p['company'] in ('Anthropic', 'OpenAI') and p['employment_status'] == 'confirmed_current', 'Outside scope')
        require(p['source_type'] in ('blog', 'professional_newsletter'), 'Outside source scope')
        require(isinstance(p['name'], str) and p['name'].strip() and not re.search(r'[@|<>\n\r]', p['name']), 'Invalid name')
        name = unicodedata.normalize('NFKC', p['name']).casefold()
        require(name not in names, 'Duplicate identity requires review')
        names.add(name)
        for f in ('writing_url', 'employment_evidence_url', 'writing_evidence_url'):
            check_url(p[f])
        site = p['writing_url'].casefold().rstrip('/')
        require(site not in sites, 'Duplicate writing source requires review')
        sites.add(site)
        d = p['employment_evidence_date']
        require(bool(re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', d)), 'Missing employment evidence date')
        require(datetime.date.fromisoformat(p['checked_on']) <= datetime.date.fromisoformat(data['snapshot_date']), 'Check date after snapshot')
        counts[p['company']]['people'] += 1
        if p['rss_url'] is not None:
            check_url(p['rss_url'])
            require(p['rss_url'] not in feeds, 'Duplicate feed requires review')
            feeds.add(p['rss_url']); counts[p['company']]['rss'] += 1
    require(people == sorted(people, key=lambda p: (p['company'],p['name'].casefold())), 'Non-deterministic ordering')
    require(data['counts'] == {'total_people':len(people),'total_rss':len(feeds),'by_company':dict(counts)}, 'Manifest count mismatch')
    for p in data['provenance']:
        co = p['company']
        require(p['candidate_count'] - sum(p['excluded'].values()) == counts[co]['people'], 'Source coverage mismatch')
        require(p['verified_feed_count'] == counts[co]['rss'], 'Verified feed reconciliation mismatch')
    return counts

def render(d):
    c=d['counts']; out=['# People and writing sources','',f"**{c['total_people']} people · {c['total_rss']} verified RSS/Atom feeds** — evidence and feed checks frozen on {d['snapshot_date']}.",'',
    'Publicly discoverable Anthropic and OpenAI employees with a verified personal professional blog or newsletter in the audited source snapshot. Not an exhaustive roster or a live employment check. A missing RSS link means no verified feed was available. Affiliation and writing-source evidence is linked for each entry. Existing links may change.','',
    'Machine-readable directory: [`registry/people.json`](registry/people.json). The two source exports contained 155 current blog/newsletter entries and 95 verified feeds; 9 community-forum profiles and 4 access-denied sites were excluded. Uncertain and former affiliations are not included in this initial directory. Links identify third-party sources; no articles or private contact details are reproduced.','']
    for company,counts in c['by_company'].items():
        out += [f"## {company} ({counts['people']} people, {counts['rss']} feeds)",'', '| Name | Writing | RSS/Atom | Public evidence (affiliation date) |','| --- | --- | --- | --- |']
        for p in d['people']:
            if p['company'] != company: continue
            rss=f"[Feed](<{p['rss_url']}>)" if p['rss_url'] else '—'
            kind='Blog' if p['source_type']=='blog' else 'Newsletter'
            out.append(f"| {p['name']} | [{kind}](<{p['writing_url']}>) | {rss} | [Affiliation](<{p['employment_evidence_url']}>) ({p['employment_evidence_date']}) · [Writing](<{p['writing_evidence_url']}>) |")
        out.append('')
    return '\n'.join(out)

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--write', action='store_true', help='Regenerate PEOPLE.md after a reviewed metadata edit')
    args=parser.parse_args(); d=json.loads(REG.read_text()); validate(d); md=render(d)
    if args.write: DOC.write_text(md)
    require(DOC.read_text()==md,'PEOPLE.md differs; regenerate with --write')
    print(f"PASS: {d['counts']['total_people']} unique people, {d['counts']['total_rss']} unique verified feeds, complete public evidence, manifest counts and rendered directory match")
if __name__ == '__main__': main()
