"""Production NPP composition. Workers build evidence; only Jobs may retain a draft."""
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import time

from hass import claims, editor, live_policy, maker_site, media, photo_polish
from hass.content_model import load_content
from hass.npp import copy, edits, identify, missing, packaging_research, picture, private_numbers, research, research_hermes, validate
from hass.npp.job import Card, Plan, owner_item
from hass.npp.reply import NAME_FROM_PHOTO, Stages, compose
from hass.ops import photos


class OfficialPage:
    """Only the independently admitted page and its robots policy may be requested.

    Use the unchanged bounded, pinned HTTPS reader. A redirect is not another
    admission, and an About link is not authority to fetch a second page.
    """
    def __init__(self, url):
        self.url = url

    def search(self, *_):
        return ()

    def fetch(self, url, seconds):
        if url != self.url:
            raise maker_site.PageError('address')

        def get(target, headers, timeout, **options):
            if headers['Accept'] == 'text/html' and target != self.url:
                raise maker_site.PageError('address')
            response = maker_site._http_get(target, headers, timeout, **options)
            if response[0] in maker_site.REDIRECTS:
                raise maker_site.PageError('address')
            return response

        clock = time.monotonic
        budget = maker_site._Budget(clock, min(seconds, maker_site.DEADLINE))
        try:
            status, kind, body = maker_site._read(url, 'text/html', get, True, time.sleep, clock, {}, robots=True, budget=budget)
        finally:
            budget.release()
        if status != 200 or not body or 'text/html' not in kind.lower() or len(body) >= maker_site.MAX_BYTES:
            raise maker_site.PageError('unreadable')
        return research.parse_page(url, date.today().isoformat(), body.decode('utf-8', 'replace'))


def _finance(work, unit):
    slot = work.request['slots'].get('intake', {})
    amount, span = slot.get('price'), slot.get('price_span')
    return private_numbers.Finance('', f'{amount} {unit}' if amount and span else None,
                                   tuple(span) if span else None,
                                   frozenset(Decimal(n) for n in slot.get('private', ())))


def _widest_claims(found):
    """One printed claim read at several widths ('Immune', 'Immune support') is one claim: keep each phrase that is not
    a contiguous run of words inside another read claim, in first-seen order (exact repeats once)."""
    words = [tuple(re.findall(r'\w+', claim.casefold())) for claim in found]
    kept, seen = [], set()
    for claim, mine in zip(found, words):
        inside = any(len(other) > len(mine) and any(other[i:i + len(mine)] == mine for i in range(len(other) - len(mine) + 1))
                     for other in words)
        if mine and not inside and mine not in seen:
            seen.add(mine)
            kept.append(claim)
    return kept


def _site_words(phrase, texts):
    """Only explicit, unambiguous owner wording; never infer a town or URL from S2/S4."""
    lines = '\n'.join(map(claims.fold, texts))
    towns = set()
    urls = set()
    # Finance parsing normalizes comma-delimited clauses to semicolons. Require
    # the town clause to immediately follow the exact owner-named maker.
    maker_clause = re.compile(r'\s*made by\s+' + re.escape(phrase or '') + r'\s*', re.I)
    for text in texts:
        follows_maker = False
        for clause in re.split(r'[;,\n]', text):
            explicit = re.fullmatch(r'\s*(?:based in|town:)\s+([\w .’\'-]+)\s*', clause, re.I)
            attached = (re.fullmatch(r"\s*([\w ’'-]+?)(?:\.\s+.+|\s+(https://\S+)(?:\s.*)?)\s*", clause, re.I)
                        if follows_maker else None)
            if found := explicit or attached:
                value = found[1].strip(' .')
                if (research._identity_field(value) and live_policy._owner_said(value, lines)
                        and (explicit or all(word[0].isupper() for word in value.split()))):
                    towns.add(value)
            standalone = re.fullmatch(r'\s*(?:(?:website|site):?\s+)?(https://\S+)\s*', clause, re.I)
            url = standalone[1] if standalone else attached[2] if attached else None
            # The anchored forms above bind the literal URL. The prose matcher
            # splits on ':' and '.' and cannot recognize an intact URL.
            if url and research._url(url):
                urls.add(url)
            follows_maker = bool(phrase and maker_clause.fullmatch(clause))
    return (next(iter(towns)) if len(towns) == 1 and phrase else '', next(iter(urls)) if len(urls) == 1 else '')


def card_note(replies, parts, label=None):
    """The one bracket of the ready prompt for the parts render_listing collected (<= bracket_max_chars).

    name_from_photo is last in drop_order, so the name-from-photo warning and its correction survive every other part,
    including the contradictory-label fallback below.
    """
    note = compose(replies, parts)
    if label and label not in note:
        # Case 31b explicitly explains the omission. Keep the one-bracket
        # cap and omit the optional picture annotation if both won't fit.
        # The name-from-photo warning outranks every other part, so it is kept here too.
        keep = {'name_from_photo': {}} if 'name_from_photo' in parts else {}
        note = compose(replies, {'maker_left_off_label': {'brand': label}, **keep}) or note
    return note


class _Wording:
    """The copy selector for ONE render of a job, and what that render shows of it.

    The first wording outcome for an identical selector input (pins and public IDs) is kept for the whole job, so a later
    version (a price-only edit, a retry, after a restart) shows the wording the owner already saw:
    - a held choice is replayed without asking again; the hold is read from the job's durable rows (`held`, a snapshot),
      and this object never writes it: a render only reports (`keep`) what its own card shows, and Jobs commits that
      with the card, so a worker finishing after the segment cap cannot replace what the cap card showed;
    - a render without remote time (the segment cap) shows the default wording, which is kept as "no choice";
    - a reply is kept for what the Writer actually rendered from it: each field it applied, field by field. A reply
      nothing of which was applied (wrong shape, an unknown field, IDs that were not offered, a handled selector error)
      showed the default wording, which is kept as "no choice" like the cap's, so a later version never asks for another."""

    def __init__(self, ask, held, remote):
        self.ask, self.held, self.remote = ask, held, remote
        self.digest, self.reply, self.asked = None, None, False

    def __call__(self, step, prompt, schema, options):
        self.digest = hashlib.sha256(json.dumps([step, prompt, schema, options], sort_keys=True).encode()).hexdigest()
        if self.digest in self.held:
            return deepcopy(self.held[self.digest])
        if not self.remote:
            return None
        self.asked, self.reply = True, None
        self.reply = self.ask(step, prompt, schema, options)
        return deepcopy(self.reply)

    def keep(self, rendered):
        """{digest: choice or None} to hold for what `rendered` (the Writer's selections) shows, or {} when nothing is new.

        None is the default wording: a render that had no remote time, or whose reply (wrong shape, an unknown field, an
        unoffered ID, prose, empty, or no answer at all after a handled selector error) the Writer did not apply, so the
        card shows the reviewed default and a later version shows that same default."""
        if self.digest is None or self.digest in self.held:
            return {}
        reply = self.reply
        if not self.asked or not isinstance(reply, dict) or reply.keys() - set(copy.FIELDS):
            return {self.digest: None}  # the Writer ignores a reply with an unknown field altogether
        applied = {key: deepcopy(choice) for key, choice in reply.items() if self._applied(key, choice, rendered.get(key))}
        return {self.digest: applied or None}

    @staticmethod
    def _applied(key, choice, shown):
        if choice is None:
            return key == 'story'  # a declined story is an answer the Writer honours
        if not isinstance(choice, dict) or not isinstance(shown, dict):
            return False
        if choice == shown:
            return True
        if key == 'name' and copy.brand_twin(choice) == shown:
            return True  # the owner named the brand with the item: the Writer showed this choice's brand twin
        # a copied description is re-rendered with other phrases of the same banks: same template, same IDs elsewhere
        return (key == 'description' and choice.get('template_id') == shown.get('template_id')
                and choice.get('fact_ids') == shown.get('fact_ids')
                and len(choice.get('phrase_ids') or ()) == len(shown.get('phrase_ids') or ()))


class ProductionStages(Stages):
    def __init__(self, conversation, pinned):
        super().__init__(pinned, start=self.start_plan, render=self.render_listing, mapper=edits.codex_mapper(step=pinned[0]['steps']['edit_map']))
        self.c, self.pinned = conversation, pinned
        labels = conversation.labels
        self.identifier = identify.Identifier(pinned, labels if getattr(labels, 'api', None) in ('ollama', 'openai')
                                              else getattr(labels, 'fallback', None))
        self.missing = missing.MissingInfo(pinned)
        self.writer = copy.Writer(pinned)
        self.selector = copy.codex_selector()

    def _job_selector(self, work, *, remote):
        """This render's copy selector (None when there is no selector): it replays the wording the job already showed."""
        return None if self.selector is None else _Wording(self.selector, getattr(work, 'wording', None) or {}, remote)

    def catalog(self):
        return load_content(editor._load(str(self.c.sdir))[2] / 'hass' / 'content')

    def clover(self):
        desk = getattr(self.c, 'till', None)
        return desk._snapshot()[0] if desk is not None else None

    def _remaining(self, work):
        return (work.deadline - self.c._now()).total_seconds()

    def _photo(self, sha):
        web = media.web_copy(self.c.settings['mediaRoot'], sha)
        data = Path(web['path']).read_bytes()
        if hashlib.sha256(data).hexdigest() != web['web_sha256']:
            raise ValueError('unbound web copy')
        return data

    def _research(self, work, maker, town, owner_url, reading):
        if not (maker.research_allowed and town):
            return ()
        url = research._url(owner_url) if owner_url else ''
        budget = self._remaining(work) - self.pinned[0]['steps']['copy_select']['timeout_s'] - 10
        if url is None or budget <= 0:
            return ()
        result = research_hermes.run(self.pinned, web=OfficialPage(url) if url else research_hermes.Web(), owner_maker=maker.phrase,
                                     owner_town=town, owner_url=url, label_brand=reading.get('brand_on_label') or '',
                                     label_confidence=reading.get('confidence', {}).get('brand', 0), budget=budget)
        return result.story_facts

    def start_plan(self, work, *, local=False):
        texts = work.request['texts']
        content = self.catalog()
        shas = work.request['attachments']
        reading = {} if local else self.identifier.read(self._photo(s) for s in shas).evidence or {}
        slot = work.request['slots'].get('intake', {})
        amount = slot.get('price') if slot.get('price_span') else None
        form, typed = missing.owner_typed_form(texts, owner_item)
        decision = self.missing.decide(reading, price=missing.OwnerPrice(amount, slot.get('sold_by')),
                                       owner_item=typed if form == 'it_is' else None,
                                       owner_named=typed if form == 'made_by' else None,
                                       owner_after_maker=missing.owner_after_maker(texts) if form is None else None,
                                       owner_texts=texts, products=content.products, makers=content.makers,
                                       clover=self.clover(), ask_counts=work.ask_counts, answered=work.answered,
                                       duplicate_confirmed=work.answers.get('duplicate') is True,
                                       near_maker_confirmed=work.answers.get('near_maker'),
                                       count_known=bool(slot.get('qty_known')) if self.c.settings.get('tillSummary') is True
                                       else None)
        packaging = None
        researched_size = None
        if (not local and self.c.settings.get('nppPackagingResearch') is True
                and shas and not decision.duplicate_sources and decision.item
                and decision.maker.state not in ('contradictory', 'near')
                and (fields := packaging_research.identity(reading))
                and missing.agrees_with_photo(decision.item, fields[1])
                and (budget := self._remaining(work) - 10) > 0):
            digest = packaging_research.binding(shas, fields)
            if digest != work.packaging_digest:
                # Executed by the stage worker, not under the conversation transaction.
                # The pump binds the result to this segment's unchanged revision before retaining it.
                notes = packaging_research.lookup(fields, budget)
                packaging = digest, notes
            else:
                notes = work.packaging_notes
            researched_size = packaging_research.proposed_size(notes, reading.get('size_text'))
        if not decision.ready:
            if decision.missing == ('identity',) and shas:
                # He gave a price and only the item is unknown: when the photo itself cannot be used (screen or
                # person in frame, or blurry), ask for the retake the raw picture step would send, not what it is.
                try:
                    retake = picture.unidentified_retake(self._photo(shas[0]), reading.get('has_person_or_screen'))
                except (OSError, ValueError):
                    retake = None
                if retake is not None:
                    return Plan(retake=retake.reason, identified=False)
            return Plan(questions=decision.questions, identified=decision.identified, packaging=packaging)
        maker = decision.maker
        town, url = _site_words(maker.phrase, texts)
        facts = self._research(work, maker, town, url, reading) if not local else ()
        private = _finance(work, '').private
        label = reading.get('brand_on_label') if maker.state == 'contradictory' else None
        if label and (validate._contact(label) or private_numbers.problem(label, private)):
            label = None
        label_words = [word for word in reading.get('label_words', []) if not validate._contact(word)
                       and not private_numbers.problem(word, private)]
        # Printed claims reach only the Writer's drop list and the owner's card note, never public text.
        label_claims = _widest_claims([claim for claim in reading.get('visible_claims') or [] if isinstance(claim, str)
                                       and not validate._contact(claim) and not private_numbers.problem(claim, private)])
        supplier = self._owner_supplier(texts)
        pack_identity = (packaging_research.identity(reading)
                         if self.c.settings.get('nppPackagingResearch') is True and len(shas) == 1
                         and maker.state == 'absent' and not supplier else None)
        if pack_identity and claims.fold(decision.item) != claims.fold(pack_identity[1]):
            pack_identity = None
        # The durable listing is a narrow projection, not a caption, full model read, or research transcript.
        return Plan(listing={
            'name': decision.item, 'category': decision.category or 'general', 'kind': reading.get('kind') or 'non-food',
            'sellingPrice': decision.price.amount, 'priceUnit': 'lb' if decision.price.unit == 'pound' else 'each',
            'maker': maker.phrase if maker.state in ('known', 'new') else None,
            'contradictoryLabel': label,
            'makerKey': maker.key, 'newMaker': maker.state == 'new', 'town': town, 'url': url,
            'facts': [{**{k: fact[k] for k in ('id', 'slot', 'value', 'url', 'quote')}, 'verdict': 'supports'} for fact in facts],
            'photo': shas[0], 'personOrScreen': reading.get('has_person_or_screen'),
            'size': reading.get('size_text'), 'labelWords': label_words, 'labelClaims': label_claims,
            **({'researchedSize': researched_size} if researched_size else {}),
            **({'packIdentity': pack_identity} if pack_identity else {}),
            **({'supplier': supplier} if supplier else {}),
            **({NAME_FROM_PHOTO: True} if decision.name_from_photo else {}),
        }, identified=True, packaging=packaging)

    def _owner_supplier(self, texts):
        """The source he typed as its own clause ("from Etto $3.50 a lb" keeps "from Etto" after the price is read),
        read by the same deterministic S10 supplier form his later "from River Farm" edit uses: no mapper, no model, no
        photo, S2 or S3 reading. Only a clause the reader turns into exactly one supplier patch counts; two different
        sources, an unclear name or any other form give none (the card then says to ask in store, as before)."""
        # The port's own pinned grammar (a stage port assembled without Stages.__init__ reads the same pinned file).
        grammar = getattr(self, 'grammar', None) or edits.Grammar(self.pinned[1])
        found = set()
        for text in texts:
            for clause in re.split(r'[;,\n]', text):
                words = ' '.join(clause.split()).strip(' .!')
                if not words:
                    continue
                edit = edits.read(grammar, words, {}, mapper=None)
                if len(edit.patch) == 1 and edit.patch[0][0] == 'supplier':
                    found.add(edit.patch[0][1])
        return found.pop() if len(found) == 1 else None

    def _picture(self, work, listing, private, *, local):
        sha = work.request['attachments'][0]
        settings = self.c.settings
        source = picture.read_text(self._photo(sha))
        source_text = ' '.join((source or '').split())
        words, person = listing['labelWords'], listing['personOrScreen']
        if sha != listing['photo']:
            current = {} if local else self.identifier.read(self._photo(s) for s in work.request['attachments']).evidence or {}
            words, person = current.get('label_words', ()), current.get('has_person_or_screen')
        # A typed net size may equal private inventory. Bind that exact printed
        # phrase independently to this source photo, not to the caption's count.
        elif (size := listing.get('size')) and copy.SIZE.fullmatch(size) and private_numbers.literal_spans(source_text, [size]):
            words = [*words, size]
        if not local and settings.get('houseRender') is True and photo_polish.enabled(settings):
            # Only the runner launches polish. Leave time for S5 and S8 before the cap.
            end = time.monotonic() + max(0, min(self._remaining(work) - 26, self.pinned[0]['steps']['picture']['hard_s']))
            while time.monotonic() < end and photo_polish.decision(settings['mediaRoot'], sha) is None:
                time.sleep(min(0.2, max(0, end - time.monotonic())))
        frozen = picture.choose(settings, sha, has_person_or_screen=person, label_words=words,
                                source_label_words=[word for word in words if private_numbers.literal_spans(source_text, [word])],
                                private_numbers_clear=lambda text, allowed: not private_numbers.picture_problem(text, source, allowed, private),
                                ocr=picture.read_text)
        return frozen, sha, source, words

    def render_listing(self, work, listing, *, local=False):
        unit = 'per lb' if listing['priceUnit'] == 'lb' else 'each'
        finance = _finance(work, unit)
        if finance.selling_price != f"{listing['sellingPrice']} {unit}" or not finance.price_span:
            return None
        frozen, sha, source, label_words = self._picture(work, listing, finance.private, local=local)
        if isinstance(frozen, photos.Retake):
            return Plan(retake=frozen.reason)
        content = self.catalog()
        texts = work.request['texts']
        owner = '\n'.join(texts)
        value = listing.get('maker')
        resolved = missing._maker(value, {}, content.makers)
        key = resolved.key if (resolved.state == 'known' or resolved.state == 'near'
                               and resolved.key == listing.get('makerKey') and work.answers.get('near_maker') is True) else None
        name = content.makers[key]['name'] if key else value or ''
        town, url = _site_words(value, texts)
        fresh = bool(value and not key and listing.get('newMaker') and value == listing.get('maker') and town)
        facts = tuple(copy.Fact(**fact) for fact in listing['facts']) if fresh and town == listing['town'] and url == listing['url'] else ()
        brand = name if live_policy._owner_said(name, '\n'.join(map(claims.fold, texts))) else ''
        label_maker = None
        if (not value and not listing.get('supplier') and sha == listing['photo']
                and self.c.settings.get('nppPackagingResearch') is True
                and (match := packaging_research.maker_on_pack(listing.get('packIdentity'), listing['name'], source,
                                                               owner, content.makers))
                and copy.plain(match[1])):
            label_maker = key = match[0]
            brand = match[1]
        researched_size = (packaging_research.size_on_pack(listing.get('researchedSize'), source)
                           if sha == listing['photo'] and self.c.settings.get('nppPackagingResearch') is True else None)
        context = copy.Context(listing['kind'], listing['category'], frozen.variant, listing['name'], owner,
                               brand=brand, maker_name=name if fresh else '', town=town if fresh else '',
                               size_text=(researched_size or listing['size'] or '') if sha == listing['photo'] else '', source_read=source or '',
                               facts=facts, private=finance.private, label_claims=tuple(listing.get('labelClaims') or ()),
                               other_descriptions=tuple(p['description'] for p in content.active_products() if p.get('description')),
                               corroborated_size=bool(researched_size), label_maker=label_maker)
        selector = self._job_selector(work, remote=not (local or self._remaining(work) < 26))
        draft, written, origin = self._candidate(context, listing, finance, content.makers, key, fresh, url, sha, selector)
        if draft is None or written is None or not frozen.matches_draft(draft):
            return None
        shot = self.c._capture(draft, candidate=True)
        if shot.get('ok') is not True or not isinstance(shot.get('picture'), bytes):
            return None
        with Path(shot['png']).open('rb') as file:
            png = file.read(media.MAX_BYTES + 1)
        if len(png) > media.MAX_BYTES or not png.startswith(media.KINDS['png']):
            return None
        image = shot['picture']
        # SiteEditor passes one clock reading to product.add and the candidate's
        # created_at. Do not read the clock again after capture (it may be a new shop day).
        added_on_now = datetime.fromisoformat(draft['created_at'])
        verdict = validate.listing(self.writer, context, written, draft, finance=finance, origin=origin,
                                   makers=content.makers, live_site=self.c.settings.get('liveSite'), photo_sha=sha,
                                   frozen_sha=frozen.image_sha256, rendered_sha=hashlib.sha256(image).hexdigest(),
                                   picture_read=picture.read_text(image), label_words=label_words,
                                   card_evidence=shot.get('cardEvidence'), card_png=png, added_on_now=added_on_now)
        if not verdict.ok:
            return None
        parts = {}
        if frozen.note:
            parts['picture_own_photo' if frozen.variant == 'raw' else 'picture_house'] = {}
        if written.basic:
            parts['basic_wording'] = {}
        if written.dropped:
            parts['claim_left_off'] = {'claim': ', '.join(written.dropped)}
        if fresh and 'story' not in written.text:
            parts['story_not_found'] = {}
        if listing.get(NAME_FROM_PHOTO):
            parts['name_from_photo'] = {}
        label = None
        if not key and not brand:
            label = listing.get('contradictoryLabel')
            parts['maker_left_off_label' if label else 'maker_left_off'] = {'brand': label} if label else {}
        note = card_note(self.replies, parts, label)
        return Card(draft, png, frozen.variant, frozen.image_path, frozen.image_sha256,
                    note, candidate=True, wording=selector.keep(written.selections) if selector is not None else None)

    def _candidate(self, context, listing, finance, makers, key, fresh, url, sha, selector):
        written = self.writer.write(context, selector)
        if written is None:
            return None, None, None
        text = written.text
        operations = []
        place = makers[key].get('place') if key else None
        if fresh and (text.get('story') or url):
            key = re.sub(r'[^a-z0-9]+', '-', claims.fold(context.maker_name)).strip('-')
            place = context.town
            operations.append({'op': 'maker.add', 'args': {'key': key, 'name': context.maker_name, 'place': place,
                               **({'story': text['story']} if text.get('story') else {}), **({'url': url} if url else {})}})
        args = {**{k: text[k] for k in ('name', 'description', 'imageAlt')}, 'category': context.category,
                'brand': context.brand or claims.PLACEHOLDER, 'photo': sha, 'sellingPrice': finance.selling_price}
        if key:
            args['producerKey'] = key
        if supplier := listing.get('supplier'):
            args['supplier'] = supplier
        origin = f'From {supplier}' if supplier else f'Based in {place}' if place else validate.ORIGIN_UNKNOWN
        operations.append({'op': 'product.add', 'args': args})
        result = self.c.editor.candidate(operations)
        return result.get('draft') if result.get('result') == 'ok' else None, written, origin

    def persist(self, draft):
        return self.c.editor.persist_candidate(draft)

    def cap(self, work, listing):
        if listing is not None:
            return self.render_listing(work, listing, local=True)
        if work.parent is not None:
            return None  # no remote mapping at the cap
        plan = self.start_plan(work, local=True)
        return (plan, self.render_listing(work, plan.listing, local=True)) if plan.listing is not None else plan


def build(conversation, pinned):
    if conversation is None or conversation.previewer is None or not all(
        callable(getattr(conversation.editor, name, None)) for name in ('candidate', 'render_candidate', 'persist_candidate')
    ):
        return None
    return ProductionStages(conversation, pinned)
