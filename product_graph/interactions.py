"""Sample network traffic around supported UI state transitions."""

import asyncio
import json


RANGE_VALUES = r"""button => {
  const dates = Array.from(button.parentElement.querySelectorAll('input'), input => {
    if (!input.checkVisibility({visibilityProperty: true}) || input.matches(':disabled')) return null;
    if (input.type === 'date') return input.value;
    const parts = input.placeholder.toLowerCase().split(/[^a-z]+/);
    const values = input.value.split(/\D+/);
    if (parts.length !== 3 || values.length !== 3 ||
        !['dd', 'mm', 'yyyy'].every(part => parts.includes(part))) return null;
    return ['yyyy', 'mm', 'dd'].map(part => values[parts.indexOf(part)]).join('-');
  });
  return dates.length === 2 && dates.every(date => date && /^\d{4}-\d{2}-\d{2}$/.test(date)) &&
    dates[0] < dates[1] ? dates : null;
}"""

CONTROLS = r"""() => {
  const describe = (element, index) => {
  const isSummary = element.matches('summary');
  const isFilter = element.matches('select, input[type=date]');
  const nativeLabel = label => {
    const copy = label.cloneNode(true);
    copy.querySelectorAll('select, input, textarea, button').forEach(control => control.remove());
    return copy.textContent;
  };
  const label = (element.getAttribute('aria-label') ||
    element.getAttribute('aria-labelledby')?.split(/\s+/).map(id => document.getElementById(id)?.textContent).join(' ') ||
    (isFilter ? Array.from(element.labels || [], nativeLabel).join(' ') : element.innerText) ||
    '').trim().replace(/\s+/g, ' ').slice(0, 160);
  const state = isSummary ? element.parentElement.open : element.getAttribute('aria-selected') === 'true';
  const visible = Boolean(label && element.checkVisibility({visibilityProperty: true}) &&
    !element.closest('a, form, [hidden], [inert], [aria-hidden=true], [aria-disabled=true]') &&
    !element.form && !element.matches(':disabled, [readonly]'));
  if (isFilter) {
    const previous = element.value;
    let next;
    const filter = element.closest('search, [role=search]') ||
      /(?:^|[^\p{L}])(?:filter|search|filtro|buscar|filtrar|filtre|recherche)(?=$|[^\p{L}])/iu.test(label);
    if (visible && filter && previous && !element.multiple) {
      if (element.matches('select')) {
        next = Array.from(element.options).find(option => option.value && option.value !== previous &&
          !option.matches(':disabled') && !option.closest('[hidden]'))?.value;
      } else {
        const draft = element.cloneNode();
        draft.value = previous;
        if (draft.step !== 'any') {
          draft.stepDown();
          if (draft.value === previous) draft.stepUp();
          if (draft.validity.valid && draft.value !== previous) next = draft.value;
        }
      }
    }
    return {element, index, label, kind: 'filter', previous, next, eligible: Boolean(next)};
  }
  if (isSummary) return {element, index, label, state, eligible: visible && !state, kind: 'disclosure'};
  const panelId = element.getAttribute('aria-controls')?.trim();
  const panel = id => id && !/\s/.test(id) && document.getElementById(id);
  const shown = target => Boolean(target?.checkVisibility?.({visibilityProperty: true}) &&
    !target.closest('[hidden], [inert], [aria-hidden=true]'));
  const target = panel(panelId);
  if (element.getAttribute('role') !== 'tab') {
    const expanded = element.getAttribute('aria-expanded');
    const expandable = target && !target.contains(element) &&
      !target.matches('dialog, form, [role=dialog], [role=alertdialog], [popover]');
    return {element, index, label, panelId, kind: 'disclosure',
      state: Boolean(expanded === 'true' && expandable && shown(target)),
      eligible: Boolean(visible && expanded === 'false' && expandable && !shown(target))};
  }
  const isPanel = target => target?.matches?.('[role=tabpanel]');
  const visiblePanel = target => isPanel(target) && shown(target);
  const tablist = element.closest('[role=tablist]');
  // A selected peer with a visible panel confirms the pattern even when the target mounts lazily.
  const selectedPeer = !target && tablist && Array.from(tablist.querySelectorAll('[role=tab][aria-selected=true]'))
    .some(peer => peer.closest('[role=tablist]') === tablist &&
      visiblePanel(panel(peer.getAttribute('aria-controls')?.trim())));
  const eligible = Boolean(visible && element.getAttribute('aria-selected') === 'false' &&
    panelId && !/\s/.test(panelId) && (isPanel(target) || (!target && selectedPeer)));
  return {element, index, label, panelId, state: state && visiblePanel(target), eligible, kind: 'tab'};
  };
  const controls = Array.from(document.querySelectorAll(
    'details > summary:first-of-type, :is(button,div,span,li)[role=tab], select, input[type=date]'
  ), describe);
  const triggers = document.querySelectorAll('button[aria-haspopup][aria-expanded][type=button]');
  const ranges = Array.from(triggers, (element, index) => {
    const previous = (__RANGE_VALUES__)(element);
    const label = (element.getAttribute('aria-label') || element.innerText || '').trim().slice(0, 160);
    return {element, index: controls.length + index, label, previous, kind: 'date_range',
      eligible: Boolean(previous && label && element.getAttribute('aria-expanded') === 'false' &&
        element.checkVisibility({visibilityProperty: true}) && !element.form &&
        !element.closest('a, form, [hidden], [inert], [aria-hidden=true], [aria-disabled=true]') &&
        !element.matches(':disabled'))};
  });
  const disclosures = document.querySelectorAll(
    'button[type=button][aria-controls][aria-expanded]:not([role],[aria-haspopup])'
  );
  return controls.concat(ranges, Array.from(disclosures, (element, index) =>
    describe(element, controls.length + ranges.length + index)
  ));
}""".replace("__RANGE_VALUES__", RANGE_VALUES)

CALENDAR_DAYS = r"""() => Array.from(document.querySelectorAll(
  '[role=grid] [role=gridcell][data-day], [role=grid] [role=gridcell][data-date]'
)).flatMap(cell => {
  const date = cell.dataset.day || cell.dataset.date;
  const button = cell.querySelector('button');
  return /^\d{4}-\d{2}-\d{2}$/.test(date) && button?.checkVisibility({visibilityProperty: true}) &&
    !button.matches(':disabled') && !button.closest('form, [hidden], [inert], [aria-disabled=true]') ?
    [{date, button}] : [];
})"""


def request_identity(record):
    return (record["method"], record["url"], tuple(record.get("query_keys", record.get("query_fields", ()))))


async def state_controls(page):
    return await page.evaluate(
        f"({CONTROLS})().map(({{element, ...control}}) => control).filter(control => control.eligible)"
    )


async def activate(page, control):
    choice = json.dumps(control)
    return await page.evaluate(f"""(() => {{
      const expected = {choice};
      const candidate = ({CONTROLS})()[expected.index];
      if (!candidate?.eligible || candidate.label !== expected.label || candidate.kind !== expected.kind)
        return false;
      if (candidate.panelId !== expected.panelId) return false;
      if (candidate.kind === 'filter') {{
        if (candidate.previous !== expected.previous || candidate.next !== expected.next) return false;
        const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(candidate.element), 'value').set;
        setter.call(candidate.element, expected.next);
        candidate.element.dispatchEvent(new Event('input', {{bubbles: true}}));
        candidate.element.dispatchEvent(new Event('change', {{bubbles: true}}));
        return true;
      }}
      if (candidate.kind === 'date_range' &&
          JSON.stringify(candidate.previous) !== JSON.stringify(expected.previous)) return false;
      candidate.element.click();
      return true;
    }})()""")


async def surface_state(page, control):
    choice = json.dumps(control)
    return await page.evaluate(f"""(() => {{
      const expected = {choice};
      const candidates = ({CONTROLS})();
      const matches = expected.panelId ? candidates.filter(item =>
        item.kind === expected.kind && item.panelId === expected.panelId && item.label === expected.label) :
        [candidates[expected.index]];
      const candidate = matches.length === 1 ? matches[0] : null;
      if (candidate?.label !== expected.label || candidate.kind !== expected.kind) return null;
      if (expected.kind === 'filter') return candidate.element.value === expected.next;
      if (expected.kind === 'date_range')
        return JSON.stringify(candidate.previous) === JSON.stringify(expected.next);
      return candidate.state;
    }})()""")


async def calendar_dates(page):
    return set(await page.evaluate(f"({CALENDAR_DAYS})().map(day => day.date)"))


async def click_calendar_date(page, date):
    return await page.evaluate(f"""(() => {{
      const matches = ({CALENDAR_DAYS})().filter(day => day.date === {json.dumps(date)});
      if (matches.length !== 1) return false;
      matches[0].button.click();
      return true;
    }})()""")


async def probe_control(page, network, url, control, *, quiet, valid_location, snapshot):
    result = {"control": {key: control[key] for key in ("index", "label", "kind")}, "network": []}
    blocked = []
    try:
        async with network.readonly_requests(blocked):
            result = await sample_transition(page, network, url, control, result, quiet, valid_location, snapshot)
    except (RuntimeError, TimeoutError) as exc:
        result.update(status="error", error=str(exc) or type(exc).__name__)
    finally:
        network.begin()
    result["blocked_requests"] = sum(blocked)
    return result


async def sample_transition(page, network, url, control, result, quiet, valid_location, snapshot):
    date_range = control["kind"] == "date_range"
    filter_probe = control["kind"] in {"filter", "date_range"}
    previous = control["previous"] if date_range else [control["previous"]] if filter_probe else []
    network.begin(query_values=previous)
    response = await asyncio.wait_for(page.goto(url, wait_until="domcontentloaded"), timeout=25)
    if response is not None and response.status >= 400:
        return {**result, "status": "http_error", "http_status": response.status}
    loading = await network.collect(quiet=quiet, query_shapes=filter_probe)
    if evidence := limited_exchange(loading):
        return rate_limited_before_activation(result, evidence)
    initial_location = await page.url()
    if valid_location(initial_location) != url:
        return {**result, "status": "page_changed"}

    network.begin(query_values=previous)
    resting = await network.collect(quiet=quiet, maximum=max(1, quiet * 2), query_shapes=filter_probe)
    if evidence := limited_exchange(resting):
        return rate_limited_before_activation(result, evidence)
    before = set((await snapshot(page))["visible_links"])
    if await page.url() != initial_location:
        return {**result, "status": "page_changed"}
    if date_range:
        visible_dates = await calendar_dates(page)
        if visible_dates or not await activate(page, control):
            return {**result, "status": "control_changed"}
        dates = sorted(date for date in await calendar_dates(page) if previous[0] < date < previous[1])
        if len(dates) < 2 or await page.url() != initial_location:
            return {**result, "status": "calendar_unconfirmed"}
        # Choose two interior dates and require both to change in a matching query.
        next_dates = [dates[len(dates) // 3], dates[(2 * len(dates) + 1) // 3]]
        control = {**control, "next": next_dates}
        network.begin(query_values=next_dates)
        activated = await click_calendar_date(page, next_dates[0])
        if activated and await page.url() == initial_location:
            activated = await click_calendar_date(page, next_dates[1])
        else:
            activated = False
    else:
        network.begin(query_values=[control["next"]] if filter_probe else [])
        activated = await activate(page, control)
    changes = await network.collect(quiet=max(0.6, quiet) if filter_probe else quiet,
                                    query_shapes=filter_probe) if activated else []
    if not activated:
        return {**result, "status": "control_changed"}
    baseline = {request_identity(record) for record in [*loading, *resting]}
    baseline_queries = {
        (request_identity(record), record["_query_shape"]) for record in [*loading, *resting]
        if "_query_shape" in record
    }
    for record in changes:
        if record["resource_type"] not in {"Fetch", "XHR"}:
            continue
        shape = record.pop("_query_shape", None)
        identity = request_identity(record)
        evidence = {**record, "also_seen_before": identity in baseline}
        if filter_probe:
            evidence["query_changed"] = (identity, shape) in baseline_queries
        result["network"].append(evidence)
    if limited_exchange(result["network"]):
        return {**result, "status": "http_error", "http_status": 429}
    location = await page.url()
    if location != initial_location and not (filter_probe and valid_location(location) == url):
        return {**result, "status": "page_changed", "destination": valid_location(location)}
    opened = await surface_state(page, control)
    if opened:
        after = await snapshot(page)
        result["links"] = sorted(set(after["visible_links"]) - before)
    status = "changed" if filter_probe else "opened"
    return {**result, "status": status if opened else "state_unconfirmed"}


def limited_exchange(records):
    return next((record for record in records
                 if record["resource_type"] in {"Fetch", "XHR"} and record.get("status") == 429), None)


def rate_limited_before_activation(result, record):
    evidence = {key: value for key, value in record.items() if key != "_query_shape"}
    return {**result, "status": "http_error", "http_status": 429,
            "network": [{**evidence, "also_seen_before": True}]}
