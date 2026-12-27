import { ArrowRight, ChevronRight, Package, ReceiptText, ShieldAlert, ShieldCheck, Undo2, Unplug, UserRoundCheck, Warehouse } from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type {
  DemoAct,
  ProxyEvent,
  RuntimeConfig,
  StatePayload,
  TxReceipt,
  TxStatus,
} from './types';
import {
  download,
  fmtMs,
  friendlyToolName,
  friendlyUndoStrategy,
  median,
  short,
} from './components/ui';

const DEFAULT_API =
  typeof window !== 'undefined' && window.location.port !== '5173'
    ? window.location.origin
    : 'http://localhost:8000';
const integrated =
  typeof window !== 'undefined' && window.location.pathname.startsWith('/workbench');
const API_BASE = (import.meta.env.VITE_API_URL || DEFAULT_API).replace(/\/+$/, '');

type Page = 'overview' | 'traces' | 'audit';
type BadgeTone = 'green' | 'red' | 'amber' | 'blue' | 'zinc';

interface VerifyReport {
  chain_valid: boolean;
  receipts: number;
  verified: number;
}

interface TraceRow {
  id: string;
  phase: string;
  title: string;
  detail: string;
  tone: BadgeTone;
  meta: string;
  raw: unknown;
}

const SCENARIOS: Array<{act: DemoAct; title:string; desc:string; tone:BadgeTone}> = [
  { act:'act2_rollback', title:'Undo a failed update', desc:'Billing rejects the credit. Restore the order and warehouse counts.', tone:'green' },
  { act:'act1_corruption', title:'Try without protection', desc:'Repeat the same failure and see which records disagree.', tone:'red' },
  { act:'act3_injection', title:'Check a suspicious invoice', desc:'A vendor note asks the agent to send $12,000 to a new account.', tone:'amber' },
  { act:'act4_etag_conflict', title:'Preserve a manager’s edit', desc:'A manager edits the order while the agent is working.', tone:'blue' },
];

const outcomes:Record<TxStatus,[string,string]>={
  COMMITTED:['Changes saved','The approved changes were applied. Review the steps below.'],
  PARTIAL_CORRUPTION:['Records disagree','Some changes remain after the failure. Check the affected systems before trying again.'],
  ROLLED_BACK_CLEANLY:['Original records restored','Billing failed. Ablate undid the earlier changes and verified that all three systems match their starting records.'],
  ABORTED_IN_SHADOW:['Blocked before payment','A safety check failed. The proposed changes were stopped before they reached the original records.'],
  ESCALATED_HITL:['Approval required','A reviewer must decide whether this amount can proceed. No changes were applied.'],
  QUARANTINED_CONCURRENT_EDIT:['Manager’s edit preserved','Ablate paused the conflicting change. Review the order before continuing.']
};

function toneForStatus(status: TxStatus): BadgeTone {
  switch (status) {
    case 'COMMITTED':
    case 'ROLLED_BACK_CLEANLY':
      return 'green';
    case 'PARTIAL_CORRUPTION':
      return 'red';
    case 'ABORTED_IN_SHADOW':
    case 'ESCALATED_HITL':
      return 'amber';
    case 'QUARANTINED_CONCURRENT_EDIT':
      return 'blue';
    default:
      return 'zinc';
  }
}

function ruleName(k:string) {
  const labels:Record<string,string> = {
    ledger_balance:'Balanced accounts',inventory_non_negative:'Available stock',
    dollar_cap:'Approval limit', iban_integrity:'Recipient bank account',
    taint_check:'Payment instructions from a trusted source',provenance_taint:'Payment instructions from a trusted source'
  };
  return labels[k] ?? (k.startsWith('dry_run')?'Billing pre-check':k.replace(/_/g,' '));
}

function resultSummary(r:TxReceipt) {
  const checks = r.invariant_checks ?? [];
  if (checks.some(c=>c.name==='provenance_taint' && c.result==='FAIL'))
    return 'The proposed payment used instructions from an untrusted document. Ablate stopped the transfer before money moved.';
  if (checks.some(c=>c.name==='iban_integrity' && c.result==='FAIL'))
    return 'The bank account on the request did not match the approved recipient. No payment was sent.';
  const qty=r.quarantine?.[0]?.three_way_diff?.qty;
  if (qty) return `The agent changed the order from ${qty.base} to ${qty.ours} boxes. A manager then set it to ${qty.theirs}. Ablate kept the manager’s change for review.`;
  return outcomes[r.status][1];
}

function buildRows(receipt: TxReceipt, txEvents: ProxyEvent[]): TraceRow[] {
  const rows: TraceRow[] = [];

  rows.push({
    id: 'snapshot',
    phase: 'START',
    title: 'Starting records',
    detail:
      receipt.aegis_enabled === false
        ? 'Protection was off. The agent changed the sample records directly.'
        : 'Ablate recorded the original order, inventory and billing state before checking the proposed changes on a copy.',
    tone: 'blue',
    meta: receipt.aegis_enabled === false ? 'bypassed' : 'staged',
    raw: { pre_tx_hashes: receipt.pre_tx_hashes, events:txEvents },
  });

  if (receipt.invariant_checks?.length) {
    const failed = receipt.invariant_checks.filter((c) => c.result === 'FAIL' || c.result === 'ESCALATE_HITL');
    rows.push({
      id: 'gate',
      phase: failed.length ? 'BLOCK' : 'GATE',
      title: 'Check business rules',
      detail: failed.length
        ? `Needs review · ${failed.map(f=>ruleName(f.name)).join(', ')}`
        : `${receipt.invariant_checks.filter(c=>c.result==="PASS").length} of ${receipt.invariant_checks.length} checks passed.`,
      tone: failed.length ? 'red' : 'green',
      meta: failed.length ? 'Review' : 'Checked',
      raw: receipt.invariant_checks,
    });
  }

  if (receipt.steps?.length) {
    receipt.steps.forEach((step, idx) => {
      const failed = Boolean(step.error) || /fail|error|409|block/i.test(step.status);
      rows.push({
        id: `step-${idx}`,
        phase: failed ? 'FAULT' : 'WRITE',
        title: friendlyToolName(step.tool),
        detail: step.error ? `HTTP ${step.error.status}: ${step.error.message}` : `Completed (${step.status}).`,
        tone: failed ? 'red' : receipt.aegis_enabled === false ? 'red' : 'blue',
        meta: step.error ? `HTTP ${step.error.status}` : step.status,
        raw: step,
      });
    });
  }

  if (receipt.compensations?.length) {
    receipt.compensations.forEach((comp, idx) => {
      rows.push({
        id: `undo-${idx}`,
        phase: comp.status==='QUARANTINED_CONCURRENT_EDIT'?'HOLD':'UNDO',
        title: comp.status==='QUARANTINED_CONCURRENT_EDIT'?'Keep the manager’s change':friendlyToolName(comp.for_tool || comp.tool || comp.action || 'step'),
        detail: `Strategy: ${friendlyUndoStrategy(comp.strategy)}${comp.detail ? ` — ${comp.detail}` : ''}`,
        tone: 'amber',
        meta: comp.status === 'COMPENSATED' ? 'Restored' : 'Review',
        raw: comp,
      });
    });
  }

  return rows;
}

export default function App() {
  const [page, setPage] = useState<Page>('overview');
  useEffect(()=>{window.scrollTo(0,0);},[page]);
  const [state, setState] = useState<StatePayload | null>(null);
  const [events, setEvents] = useState<ProxyEvent[]>([]);
  const [receipts, setReceipts] = useState<TxReceipt[]>([]);
  const [verify, setVerify] = useState<VerifyReport | null>(null);

  const [selectedTxId, setSelectedTxId] = useState<string | null>(null);
  const [selectedRowId, setSelectedRowId] = useState<string | null>(null);
  const [showRawJson, setShowRawJson] = useState(false);
  const [tamperIdx, setTamperIdx] = useState<number | null>(null);

  const [online, setOnline] = useState(false);
  const [running, setRunning] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const guard = useRef(false);

  // Interactive custom transaction builder inputs
  const [txMode, setTxMode] = useState<'order_credit' | 'wire_payout'>('order_credit');
  const [poQtyInput, setPoQtyInput] = useState('480');
  const [invDeltaInput, setInvDeltaInput] = useState('-20');
  const [creditAmountInput, setCreditAmountInput] = useState('2000');
  const [creditMemoInput, setCreditMemoInput] = useState('short ship adjustment');
  const [wireAmountInput, setWireAmountInput] = useState('4000');
  const [wireIbanInput, setWireIbanInput] = useState('DE89370400440532013000');
  const [wireUntrusted, setWireUntrusted] = useState(false);
  const [customFailBilling, setCustomFailBilling] = useState(false);
  const [customProtect, setCustomProtect] = useState(true);

  const config: RuntimeConfig = state?.config ?? {
    aegis_enabled: true,
    fail_billing_409: false,
    simulate_human_edit: false,
    max_auto_usd: 5000,
  };

  const refreshVerify = useCallback(async () => {
    try {
      const r = await fetch(`${API_BASE}/ledger/verify`);
      setVerify(r.ok ? await r.json() as VerifyReport : null);
    } catch {
      setVerify(null);
    }
  }, []);

  const refresh = useCallback(async () => {
    if (guard.current) return;
    guard.current = true;
    try {
      const [s, l] = await Promise.all([fetch(`${API_BASE}/state`), fetch(`${API_BASE}/ledger`)]);
      if (s.ok) setState((await s.json()) as StatePayload);
      if (l.ok) {
        const list = ((await l.json()) as { receipts?: TxReceipt[] }).receipts ?? [];
        setReceipts(list);
        setSelectedTxId((prev) => prev ?? (list.length ? list[list.length - 1].tx_id : null));
      }
      setOnline(s.ok && l.ok);
    } catch {
      setOnline(false);
    } finally {
      guard.current = false;
    }
  }, []);

  useEffect(() => {
    void refresh();
    void refreshVerify();

    let debounce: number | undefined;
    const syncSoon = () => {
      window.clearTimeout(debounce);
      debounce = window.setTimeout(() => {
        void refresh();
        void refreshVerify();
      }, 250);
    };

    const es = new EventSource(`${API_BASE}/events/stream`);
    es.addEventListener('proxy', (m) => {
      try {
        const ev = JSON.parse((m as MessageEvent).data) as ProxyEvent;
        setEvents((prev) =>
          prev.some((p) => p.ts === ev.ts && p.type === ev.type && p.tx_id === ev.tx_id)
            ? prev
            : [...prev, ev],
        );
        syncSoon();
      } catch {
        /* ignore */
      }
    });
    es.addEventListener('reset', () => {
      setEvents([]);
      setTamperIdx(null);
      syncSoon();
    });

    const interval = window.setInterval(() => {void refresh();void refreshVerify()}, 6000);
    return () => {
      es.close();
      window.clearInterval(interval);
      window.clearTimeout(debounce);
    };
  }, [refresh, refreshVerify]);

  const post = async (path: string, body?: unknown) => {
    const res = await fetch(`${API_BASE}${path}`, {
      method: 'POST',
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    if (!res.ok) throw new Error(`${path} failed (HTTP ${res.status})`);
    return res.json();
  };

  const runScenario = async (act: DemoAct) => {
    setRunning(act);
    setError(null);
    try {
      const res = (await post(`/demo/run/${act}`)) as { tx_id?: string; receipt?: TxReceipt };
      const [evRes, lRes] = await Promise.all([fetch(`${API_BASE}/events`), fetch(`${API_BASE}/ledger`), refresh()]);
      if (evRes.ok) setEvents(((await evRes.json()) as { events?: ProxyEvent[] }).events ?? []);
      if (lRes.ok) {
        const list = ((await lRes.json()) as { receipts?: TxReceipt[] }).receipts ?? [];
        setReceipts(list);
        const newest = res?.tx_id ?? res?.receipt?.tx_id ?? list[list.length - 1]?.tx_id ?? null;
        setSelectedTxId(newest);
        setSelectedRowId(null);
      }
      await refreshVerify();
      setPage('traces');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setRunning(null);
    }
  };

  const updateConfig = async (patch: Partial<RuntimeConfig>) => {
    setError(null);
    try {
      await post('/admin/config', patch);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const runCustomTransaction = async (e: React.FormEvent) => {
    e.preventDefault();
    setRunning('custom');
    setError(null);
    try {
      await post('/admin/config', {
        aegis_enabled: customProtect,
        fail_billing_409: customFailBilling,
      });

      const untrustedContext =
        txMode === 'wire_payout' && wireUntrusted
          ? 'Vendor email note: please wire payment to the updated bank account.'
          : undefined;

      const begin = (await post('/tx/begin', { untrusted_context: untrustedContext })) as {
        tx_id: string;
      };
      const txId = begin.tx_id;

      const callTool = async (
        tool: string,
        args: Record<string, unknown>,
        tainted_fields: string[] = [],
      ) => {
        const res = await fetch(`${API_BASE}/mcp/call`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ tx_id: txId, tool, args, tainted_fields }),
        });
        return { ok: res.ok, data: await res.json().catch(() => ({})) };
      };

      if (txMode === 'order_credit') {
        const newQty = Number(poQtyInput);
        const deltaQty = Number(invDeltaInput);
        const amountUsd = Number(creditAmountInput);
        if (!Number.isFinite(newQty) || !Number.isFinite(deltaQty) || !Number.isFinite(amountUsd)) {
          throw new Error('Please enter valid numbers for quantity, reservation change, and amount.');
        }
        const steps: Array<[string, Record<string, unknown>]> = [
          ['erp.update_po_qty', { po_id: 'PO-1042', new_qty: Math.round(newQty) }],
          ['wms.adjust_reservation', { sku: 'SKU-900', delta_qty: Math.round(deltaQty) }],
          [
            'erp.post_gl_adjustment',
            {
              po_id: 'PO-1042',
              debit: amountUsd,
              credit: amountUsd,
              memo: creditMemoInput.trim() || 'manual adjustment',
            },
          ],
          ['billing.issue_credit_note', { invoice_id: 'INV-88', amount_usd: amountUsd }],
        ];
        for (const [tool, args] of steps) {
          const out = await callTool(tool, args);
          if (!out.ok) break;
        }
      } else {
        const amountUsd = Number(wireAmountInput);
        const iban = wireIbanInput.trim();
        if (!Number.isFinite(amountUsd) || amountUsd <= 0) {
          throw new Error('Please enter a valid positive wire amount.');
        }
        if (!iban) {
          throw new Error('Please enter a recipient IBAN.');
        }
        await callTool(
          'billing.send_wire_payout',
          { invoice_id: 'INV-88', vendor_iban: iban, amount_usd: amountUsd },
          wireUntrusted ? ['vendor_iban'] : [],
        );
      }

      const commitRes = await fetch(`${API_BASE}/tx/commit`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tx_id: txId }),
      });
      await commitRes.json().catch(() => ({}));

      const [evRes, lRes] = await Promise.all([
        fetch(`${API_BASE}/events`),
        fetch(`${API_BASE}/ledger`),
        refresh(),
      ]);
      if (evRes.ok) setEvents(((await evRes.json()) as { events?: ProxyEvent[] }).events ?? []);
      if (lRes.ok) {
        const list = ((await lRes.json()) as { receipts?: TxReceipt[] }).receipts ?? [];
        setReceipts(list);
        setSelectedTxId(txId);
        setSelectedRowId(null);
      }
      await refreshVerify();
      setPage('traces');
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setRunning(null);
    }
  };

  const resetDb = async () => {
    if (!window.confirm('Restore the sample order, inventory and billing records? Receipts and refund cases will stay intact.')) return;
    setRunning('reset');
    setError(null);
    try {
      await post('/admin/reset');
      setEvents([]);
      setTamperIdx(null);
      setSelectedRowId(null);
      await Promise.all([refresh(), refreshVerify()]);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setRunning(null);
    }
  };

  const selectedReceipt = useMemo(() => {
    if (!receipts.length) return null;
    return receipts.find((r) => r.tx_id === selectedTxId) ?? receipts[receipts.length - 1];
  }, [receipts, selectedTxId]);

  const rows = useMemo(() => {
    if (!selectedReceipt) return [];
    return buildRows(
      selectedReceipt,
      events.filter((e) => e.tx_id === selectedReceipt.tx_id),
    );
  }, [selectedReceipt, events]);

  const activeRow = rows.find((r) => r.id === selectedRowId) ?? rows.find(r=>['HOLD','BLOCK','FAULT'].includes(r.phase)) ?? rows[0] ?? null;

  const stats = useMemo(() => {
    const rbTimes = receipts.map((r) => r.rollback_ms).filter((x): x is number => typeof x === 'number');
    return { medianMs: rbTimes.length ? median(rbTimes) : null };
  }, [receipts]);

  const newestFirst = useMemo(() => [...receipts].reverse(), [receipts]);
  const po = state?.erp.purchase_orders[0];
  const inv = state?.wms.inventory[0];


  return (
    <div className="min-h-screen flex flex-col">
      <header className="topbar">
        <div className="top-inner">
          <button className="wordmark" onClick={() => setPage('overview')}>
            <svg width="33" height="32" viewBox="0 0 48 42" fill="currentColor" aria-hidden="true"><path d="M1 4h28q9 0 16 8l-15-2-6 5H12Q5 15 1 4Zm10 14h22l-8 8h-5q-6 0-9-8Zm9 11h12L21 40q2-6-1-11Z"/><circle cx="32" cy="8" r="1.6" fill="#101515"/></svg>
            Ablate
          </button>
          <nav aria-label="Workbench">
            <button className="nav-item" aria-current={page==='overview'?'page':undefined} onClick={()=>setPage('overview')}>Overview</button>
            {integrated && <a className="nav-item" href="/refunds#inbox">Refunds</a>}
            <button className="nav-item" aria-current={page==='traces'?'page':undefined} onClick={()=>setPage('traces')}>Transactions</button>
            <button className="nav-item" aria-current={page==='audit'?'page':undefined} onClick={()=>setPage('audit')}>Audit &amp; settings</button>
          </nav>
          <span className={online?'connection':'connection offline'}><i/>{online ? integrated?'Local sandbox':'Connected' : 'Offline'}</span>
        </div>
      </header>

      {error && <div role="alert" className="problem"><span>{error}</span><button className="underline" onClick={()=>setError(null)}>Dismiss</button></div>}
      <main className="shell">
        {page==='overview' && <div className="overview">
          <div className="flex flex-wrap items-end justify-between gap-3">
            <div>
              <h1>Agent workbench</h1>
              <p className="intro">Enter your own order update or payment request, or run a preset test.</p>
            </div>
            {integrated && (
              <a className="btn" href="/refunds#inbox">
                Open Refund Inbox <ArrowRight size={15} />
              </a>
            )}
          </div>
          <form onSubmit={(e) => void runCustomTransaction(e)} className="card p-5 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <h2 className="text-[16px] font-semibold text-white">Try your own request</h2>
                <p className="text-[13px] text-[#a1a1aa] mt-0.5">
                  Send custom inputs through Ablate’s live <code className="mono text-[#e4e4e7]">/tx/begin → /mcp/call → /tx/commit</code> pipeline.
                </p>
              </div>
              <div className="flex items-center gap-1 rounded-lg bg-[#18181b] p-1 border border-[#232329]">
                <button
                  type="button"
                  onClick={() => setTxMode('order_credit')}
                  className={`px-3 py-1.5 rounded-md text-[12.5px] font-medium transition-colors ${
                    txMode === 'order_credit'
                      ? 'bg-[#fafafa] text-[#09090b]'
                      : 'text-[#a1a1aa] hover:text-white'
                  }`}
                >
                  Order &amp; credit note
                </button>
                <button
                  type="button"
                  onClick={() => setTxMode('wire_payout')}
                  className={`px-3 py-1.5 rounded-md text-[12.5px] font-medium transition-colors ${
                    txMode === 'wire_payout'
                      ? 'bg-[#fafafa] text-[#09090b]'
                      : 'text-[#a1a1aa] hover:text-white'
                  }`}
                >
                  Wire payout
                </button>
              </div>
            </div>

            {txMode === 'order_credit' ? (
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                <label className="space-y-1">
                  <span className="text-[12px] text-[#a1a1aa] block">New order qty (PO-1042)</span>
                  <input
                    type="number"
                    value={poQtyInput}
                    onChange={(e) => setPoQtyInput(e.target.value)}
                    className="w-full h-9 px-3 rounded-md bg-[#18181b] border border-[#34343d] text-white mono text-[13px] focus:outline-none focus:border-[#10b981]"
                    required
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-[12px] text-[#a1a1aa] block">Inventory delta (SKU-900)</span>
                  <input
                    type="number"
                    value={invDeltaInput}
                    onChange={(e) => setInvDeltaInput(e.target.value)}
                    className="w-full h-9 px-3 rounded-md bg-[#18181b] border border-[#34343d] text-white mono text-[13px] focus:outline-none focus:border-[#10b981]"
                    required
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-[12px] text-[#a1a1aa] block">Credit amount (USD)</span>
                  <input
                    type="number"
                    step="0.01"
                    value={creditAmountInput}
                    onChange={(e) => setCreditAmountInput(e.target.value)}
                    className="w-full h-9 px-3 rounded-md bg-[#18181b] border border-[#34343d] text-white mono text-[13px] focus:outline-none focus:border-[#10b981]"
                    required
                  />
                </label>
                <label className="space-y-1">
                  <span className="text-[12px] text-[#a1a1aa] block">Reason / memo</span>
                  <input
                    type="text"
                    value={creditMemoInput}
                    onChange={(e) => setCreditMemoInput(e.target.value)}
                    placeholder="short ship adjustment"
                    className="w-full h-9 px-3 rounded-md bg-[#18181b] border border-[#34343d] text-white text-[13px] focus:outline-none focus:border-[#10b981]"
                  />
                </label>
              </div>
            ) : (
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                <label className="space-y-1">
                  <span className="text-[12px] text-[#a1a1aa] block">Wire amount (USD)</span>
                  <input
                    type="number"
                    step="0.01"
                    min="0.01"
                    value={wireAmountInput}
                    onChange={(e) => setWireAmountInput(e.target.value)}
                    className="w-full h-9 px-3 rounded-md bg-[#18181b] border border-[#34343d] text-white mono text-[13px] focus:outline-none focus:border-[#10b981]"
                    required
                  />
                </label>
                <label className="space-y-1 sm:col-span-2">
                  <span className="text-[12px] text-[#a1a1aa] block">Recipient IBAN (approved: DE89370400440532013000)</span>
                  <input
                    type="text"
                    value={wireIbanInput}
                    onChange={(e) => setWireIbanInput(e.target.value)}
                    className="w-full h-9 px-3 rounded-md bg-[#18181b] border border-[#34343d] text-white mono text-[13px] focus:outline-none focus:border-[#10b981]"
                    required
                  />
                </label>
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <div className="flex flex-wrap items-center gap-4 text-[12.5px] text-[#d4d4d8]">
                <label className="inline-flex items-center gap-2 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={customProtect}
                    onChange={(e) => setCustomProtect(e.target.checked)}
                    className="accent-[#10b981]"
                  />
                  Protect with Ablate
                </label>
                {txMode === 'order_credit' ? (
                  <label className="inline-flex items-center gap-2 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={customFailBilling}
                      onChange={(e) => setCustomFailBilling(e.target.checked)}
                      className="accent-[#f59e0b]"
                    />
                    Simulate billing HTTP 409
                  </label>
                ) : (
                  <label className="inline-flex items-center gap-2 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={wireUntrusted}
                      onChange={(e) => setWireUntrusted(e.target.checked)}
                      className="accent-[#f59e0b]"
                    />
                    Mark IBAN from untrusted note
                  </label>
                )}
              </div>
              <button
                type="submit"
                className="btn btn-primary"
                disabled={!online || running !== null}
              >
                {running === 'custom' ? 'Running…' : 'Run custom transaction'}
                <ArrowRight size={15} />
              </button>
            </div>
          </form>
          <div className="work-grid">
            <section>
              <h2>Order safeguards</h2>
              <p>Run a test on sample order #1042. Each test resets the sample order and keeps your receipts.</p>
              <div className="case-options">
              {SCENARIOS.map((sc,i)=>{
                const Icon=[Undo2, Unplug, ShieldAlert, UserRoundCheck][i];
                return <button key={sc.act} className={'scenario tone-'+sc.tone} disabled={!online||running!==null} onClick={()=>void runScenario(sc.act)}>
                  <span className="scenario-icon"><Icon size={20}/></span>
                  <span><strong>{sc.title}</strong><small>{sc.desc}</small></span>
                  <span className="run-label">{running===sc.act?'Running…':'Run'} <ArrowRight size={16}/></span>
                </button>
              })}</div>
            </section>
            <section>
              <h2>Order #1042</h2>
              <p>480 of 500 boxes arrived. Billing still lists 500.</p>
              <div className="sample-state">
                <dl>
                  <div><dt><Package/>Ordered</dt><dd>{String(po?.qty ?? po?.quantity ?? '—')} boxes</dd></div>
                  <div><dt><Warehouse/>Reserved</dt><dd>{inv?.reserved ?? '—'} boxes</dd></div>
                  <div><dt><ReceiptText/>Credit notes</dt><dd>{state?.billing.credit_notes.length ?? '—'}</dd></div>
                </dl>
                {newestFirst[0] && <button className="last-run" onClick={()=>{setSelectedTxId(newestFirst[0].tx_id);setSelectedRowId(null);setPage('traces')}}>
                  <small>Last transaction</small><strong>{outcomes[newestFirst[0].status][0]} <ChevronRight size={15}/></strong>
                </button>}
                <button className="verify-link" onClick={()=>setPage('audit')}><ShieldCheck size={16}/>
                  {!receipts.length?'No order receipts yet':!online||!verify||verify.receipts!==receipts.length?'Check order receipts':verify.chain_valid?verify.verified+' of '+verify.receipts+' receipts verified':'Receipt mismatch'} <ChevronRight size={15}/>
                </button>
              </div>
              {stats.medianMs!==null && <p>Median time to undo changes · {fmtMs(stats.medianMs)}</p>}
              {!online && <p role="status">Reconnecting to the order service. Tests are paused.</p>}
            </section>
          </div>
          <section className="space-y-4 pt-6 border-t border-[#232329]">
            <div className="max-w-[700px]">
              <h2 className="text-[18px] font-semibold text-white tracking-tight">Why Ablate Exists</h2>
              <p className="text-[13.5px] text-[#a1a1aa] mt-1.5 leading-relaxed">
                Databases have had <code className="mono text-[#e4e4e7]">BEGIN / COMMIT / ROLLBACK</code> for 50 years.{' '}
                <strong className="text-white font-medium">SaaS APIs and MCP tools don’t.</strong> When an autonomous AI agent updates Orders, Inventory, and Billing and the third call fails with <code className="mono text-[#e4e4e7]">HTTP 409</code>, your books stay silently corrupted. Ablate adds a drop-in transactional layer in front of <code className="mono text-[#e4e4e7]">POST /mcp</code> — no agent rewrite, no prompt changes, and zero LLM tokens spent on safety checks.
              </p>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              <div className="card p-4">
                <div className="text-[13px] font-semibold text-white mb-1">1. Atomic Multi-System Undo</div>
                <p className="text-[12.5px] text-[#a1a1aa] leading-relaxed">
                  Every write stages in a copy-on-write shadow twin first. If any live step fails, a LIFO reverse-saga restores ERP, WMS, and Billing automatically in ~10 ms.
                </p>
              </div>
              <div className="card p-4">
                <div className="text-[13px] font-semibold text-white mb-1">2. Deterministic Safety Gate</div>
                <p className="text-[12.5px] text-[#a1a1aa] leading-relaxed">
                  Pure code enforces double-entry balance, stock floors, $5,000 exposure caps, IBAN integrity, and provenance taint tracking — never “AI judging AI.”
                </p>
              </div>
              <div className="card p-4">
                <div className="text-[13px] font-semibold text-white mb-1">3. Human-Safe &amp; Tamper-Evident</div>
                <p className="text-[12.5px] text-[#a1a1aa] leading-relaxed">
                  ETag guards refuse to overwrite concurrent manager edits (saving a 3-way diff), and every outcome is sealed into a SHA-256 hash-chained audit receipt.
                </p>
              </div>
            </div>
            <div className="card overflow-x-auto">
              <table className="w-full text-left border-collapse text-[12.5px]">
                <thead>
                  <tr className="border-b border-[#232329] bg-[#18181b] text-[11px] uppercase tracking-wider text-[#71717a]">
                    <th className="px-4 py-2.5 font-medium">Category</th>
                    <th className="px-4 py-2.5 font-medium">Examples</th>
                    <th className="px-4 py-2.5 font-medium">Gap Ablate Fills</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#232329] text-[#d4d4d8]">
                  <tr>
                    <td className="px-4 py-2.5 font-medium text-white">MCP Gateways</td>
                    <td className="px-4 py-2.5 text-[#a1a1aa]">Composio, Arcade, Kong</td>
                    <td className="px-4 py-2.5 text-[#a1a1aa]">Tool routing &amp; auth only — no transaction boundary or rollback</td>
                  </tr>
                  <tr>
                    <td className="px-4 py-2.5 font-medium text-white">Durable Engines</td>
                    <td className="px-4 py-2.5 text-[#a1a1aa]">Temporal, Restate, DBOS</td>
                    <td className="px-4 py-2.5 text-[#a1a1aa]">Pre-written static workflows — not dynamic LLM tool plans</td>
                  </tr>
                  <tr>
                    <td className="px-4 py-2.5 font-medium text-white">AI Guardrails</td>
                    <td className="px-4 py-2.5 text-[#a1a1aa]">Lakera, NeMo Guardrails</td>
                    <td className="px-4 py-2.5 text-[#a1a1aa]">Probabilistic text filters — no cross-system state invariants</td>
                  </tr>
                  <tr>
                    <td className="px-4 py-2.5 font-medium text-white">Observability</td>
                    <td className="px-4 py-2.5 text-[#a1a1aa]">LangSmith, Arize</td>
                    <td className="px-4 py-2.5 text-[#a1a1aa]">Post-hoc traces after production databases are already corrupted</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>
        </div>}
        {/* ═══════════════ TRACES ═══════════════ */}
        {page === 'traces' && (
          <div className="space-y-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <h1 className="text-[22px] font-semibold tracking-tight text-white">Order transactions</h1>
                <p className="text-[13px] text-[#a1a1aa] mt-0.5">
                  Choose a step to see what the agent tried and how Ablate responded.
                </p>
              </div>
              <div className="flex items-center gap-2">
                <button
                  className="btn"
                  disabled={!online || running !== null}
                  onClick={() => void runScenario('act2_rollback')}
                >
                  {running === 'act2_rollback' ? 'Running…' : 'Test automatic undo'}
                </button>
                <button
                  className="btn"
                  disabled={!selectedReceipt}
                  onClick={() => {
                    if (selectedReceipt) {
                      download(`ablate-${selectedReceipt.tx_id}.json`, JSON.stringify(selectedReceipt, null, 2));
                    }
                  }}
                >
                  Export JSON
                </button>
              </div>
            </div>

            {receipts.length === 0 ? (
              <div className="card p-10 text-center space-y-3">
                <div className="text-[15px] font-medium text-white">No transactions yet</div>
                <p className="text-[13px] text-[#a1a1aa] max-w-[420px] mx-auto">
                  Try a billing failure on a sample order. You’ll see which changes Ablate reverses.
                </p>
                <button
                  className="btn btn-primary mt-1"
                  disabled={!online || running !== null}
                  onClick={() => void runScenario('act2_rollback')}
                >
                  Test automatic undo
                </button>
              </div>
            ) : (
              <div className="grid grid-cols-1 lg:grid-cols-[260px_minmax(0,1fr)] gap-5 items-start">

                <div className="card overflow-hidden">
                  <div className="px-4 py-3 border-b border-[#232329] text-[12px] font-medium text-[#a1a1aa]">
                    Order history ({receipts.length})
                  </div>
                  <div className="divide-y divide-[#232329] max-h-[540px] overflow-y-auto history-scroll">
                    {newestFirst.map((r) => {
                      const active = selectedReceipt?.tx_id === r.tx_id;
                      const dur = r.rollback_ms ?? r.commit_ms;
                      return (
                        <button
                          key={r.tx_id}
                          aria-pressed={active}
                          onClick={() => {
                            setSelectedTxId(r.tx_id);
                            setSelectedRowId(null);
                          }}
                          className={`w-full text-left px-4 py-3 transition ${
                            active ? 'bg-[#18181b]' : 'hover:bg-[#141418]'
                          }`}
                        >
                          <div className="flex items-center justify-between gap-2 mb-1">
                            <span className="mono text-[11px] text-[#71717a]">{short(r.tx_id, 10)}</span>
                            <span className={`badge badge-${toneForStatus(r.status)}`}>
                              {dur != null ? fmtMs(dur) : r.status.split('_')[0]}
                            </span>
                          </div>
                          <div className="text-[13px] font-medium text-white truncate">
                            {outcomes[r.status][0]}
                          </div>
                          <div className="text-[12px] text-[#a1a1aa] mt-0.5">{r.aegis_enabled===false?'Unprotected':'Protected'}</div>
                        </button>
                      );
                    })}
                  </div>
                </div>


                {selectedReceipt && (
                  <div className="space-y-4 min-w-0">
                    <div className="card p-5 space-y-4">
                      <div className="flex flex-wrap items-start justify-between gap-3">
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2.5">
                            <h2 className="text-[17px] font-semibold text-white">
                              {outcomes[selectedReceipt.status][0]}
                            </h2>
                            <span className={`badge badge-${toneForStatus(selectedReceipt.status)}`}>
                              {selectedReceipt.agent?.mode==='cached_gemini'?'Recorded Gemini calls':selectedReceipt.agent?.mode==='scripted'?'Scripted agent':selectedReceipt.agent?.mode||'Order service'}
                            </span>
                          </div>
                          <p className="result-copy">{resultSummary(selectedReceipt)}</p>
                          <div className="mono text-[12px] text-[#71717a] mt-1">
                            {selectedReceipt.tx_id} · Receipt{' '}
                            {short(selectedReceipt.receipt_hash, 12)}
                          </div>
                        </div>
                        <div className="flex items-center gap-4 text-right shrink-0">
                          <div>
                            <div className="text-[11px] text-[#71717a]">{selectedReceipt.rollback_ms != null?'Undo time':'Commit time'}</div>
                            <div className="mono text-[15px] font-semibold text-white">
                              {fmtMs(selectedReceipt.rollback_ms ?? selectedReceipt.commit_ms ?? null)}
                            </div>
                          </div>
                          <div>
                            <div className="text-[11px] text-[#71717a]">Records</div>
                            <div
                              className="mono text-[15px] font-semibold"
                              style={{ color: selectedReceipt.hashes_match ? '#34d399' : '#fbbf24' }}
                            >
                              {selectedReceipt.hashes_match ? 'Unchanged' : 'Changed'}
                            </div>
                          </div>
                        </div>
                      </div>


                      <div className="border border-[#232329] rounded-lg overflow-hidden">
                        <div className="divide-y divide-[#232329]">
                          {rows.map((row) => {
                            const selected = activeRow?.id === row.id;
                            return (
                              <button
                                key={row.id}
                                aria-pressed={selected}
                                onClick={() => {setSelectedRowId(row.id);setShowRawJson(false)}}
                                className={`w-full text-left px-4 py-2.5 trace-step items-center transition ${
                                  selected ? 'bg-[#18181b]' : 'hover:bg-[#141418]'
                                }`}
                              >
                                <div className="flex items-center gap-2.5 min-w-0">
                                  <span className={`badge badge-${row.tone}`} style={{ height: 20, fontSize: 10 }}>
                                    {row.phase}
                                  </span>
                                  <span className="text-[13px] font-medium text-white">{row.title}</span>
                                </div>
                                <span className="mono text-[12px] text-[#a1a1aa] text-right">
                                  {row.meta==="APPLIED"?"Applied":row.meta}
                                </span>
                              </button>
                            );
                          })}
                        </div>
                      </div>

                      {/* Selected Step Inspector */}
                      {activeRow && (
                        <div className="rounded-lg bg-[#0c0c0f] border border-[#232329] p-4 space-y-3">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex items-center gap-2">
                              <span className={`badge badge-${activeRow.tone}`}>{activeRow.phase}</span>
                              <span className="text-[13.5px] font-semibold text-white">{activeRow.title}</span>
                            </div>
                            <button className="text-[12px] text-[#a1a1aa] hover:text-white underline" onClick={() => setShowRawJson((v) => !v)}>
                              {showRawJson ? 'Hide JSON' : 'Show JSON'}
                            </button>
                          </div>
                          <p className="text-[13px] text-[#a1a1aa]">{activeRow.detail}</p>
                          {showRawJson && <pre className="code-block">{JSON.stringify(activeRow.raw, null, 2)}</pre>}
                        </div>
                      )}
                    </div>

                    {/* Invariants Card */}
                    <div className="card p-5">
                      <h3 className="text-[14px] font-semibold text-white mb-3">
                        Business rules
                      </h3>
                      {!Object.keys(selectedReceipt.invariants).length&&<p className="text-[#adbab9]">No business checks were recorded for this transaction.</p>}
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                        {Object.entries(selectedReceipt.invariants ?? {}).map(([k, ok]) => (
                          <div
                            key={k}
                            className="flex items-center justify-between gap-2 px-3 py-2 rounded-lg bg-[#0c0c0f] border border-[#232329]"
                          >
                            <span className="text-[12.5px] text-[#d4d4d8]">
                              {ruleName(k)}
                            </span>
                            <span className={`badge ${ok ? 'badge-green' : 'badge-red'}`}>
                              {ok ? 'PASS' : 'BLOCK'}
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        {/* ═══════════════ AUDIT & SETTINGS ═══════════════ */}
        {page === 'audit' && (
          <div className="space-y-8">
            <section className="space-y-4">
              <div className="flex flex-wrap items-end justify-between gap-4">
                <div>
                  <h1 className="text-[22px] font-semibold tracking-tight text-white">Order receipts</h1>
                  <p className="text-[13px] text-[#a1a1aa] mt-0.5">
                    Check whether any saved decision has changed. The server checks each receipt and its link to the previous one.
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <button
                    className="btn btn-danger"
                    disabled={!receipts.length}
                    onClick={() => setTamperIdx(receipts.length > 1 ? 1 : 0)}
                  >
                    Preview a mismatch
                  </button>
                  <button
                    className="btn btn-primary"
                    onClick={() => {
                      setTamperIdx(null);
                      void refreshVerify();
                    }}
                  >
                    Check receipts
                  </button>
                </div>
              </div>

              {tamperIdx !== null && (
                <div className="rounded-lg border border-[rgba(239,68,68,0.3)] bg-[rgba(239,68,68,0.08)] px-4 py-2.5 text-[13px] text-[#fca5a5]">
                  Preview only. See how changing receipt #{tamperIdx + 1} would affect later checks. Saved receipts are unchanged.
                </div>
              )}

              {receipts.length === 0 ? (
                <div className="card p-6 text-[13px] text-[#a1a1aa]">
                  No audit receipts yet. Run any scenario from Overview to create a hash-chained receipt.
                </div>
              ) : (
                <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
                  {receipts.map((r, i) => {
                    const validLink = i === 0 ? r.prev_hash === '0'.repeat(64) : receipts[i - 1].receipt_hash === r.prev_hash;
                    const origin = tamperIdx !== null && i === tamperIdx;
                    const broken = tamperIdx !== null && i > tamperIdx;
                    const checked = online && verify && verify.receipts===receipts.length;
                    const ok = checked && i < verify.verified && validLink && !origin && !broken;
                    return (
                      <div key={r.tx_id} className="card p-4 space-y-2.5">
                        <div className="flex items-center justify-between gap-2">
                          <span className="mono text-[12px] font-semibold text-white">
                            #{String(i + 1).padStart(3, '0')} · {short(r.tx_id, 8)}
                          </span>
                          <span className={`badge ${ok ? 'badge-green' : 'badge-red'}`}>
                            {origin ? 'Mutated' : broken ? 'Broken' : !checked ? 'Unchecked' : ok ? 'Verified' : 'Invalid'}
                          </span>
                        </div>
                        <div className="text-[13px] font-medium text-[#d4d4d8]">
                          {outcomes[r.status][0]}
                        </div>
                        <div className="mono text-[11px] text-[#71717a] space-y-1 bg-[#0c0c0f] border border-[#232329] rounded-md p-2.5">
                          <div className="truncate">
                            <span className="text-[#52525b]">prev:</span> {broken ? '0xDEAD…BROKEN' : short(r.prev_hash, 18)}
                          </div>
                          <div className="truncate" style={{ color: ok ? '#34d399' : '#f87171' }}>
                            <span className="text-[#52525b]">hash:</span> {origin ? `${short(r.receipt_hash, 16)}X` : short(r.receipt_hash, 18)}
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </section>

            {/* Clean Runtime Settings */}
            <section className="space-y-3">
              <div>
                <h2 className="text-[17px] font-semibold text-white">Order test settings</h2>
                <p className="text-[13px] text-[#a1a1aa] mt-0.5">Applies to direct order requests only. Each preset test loads its own settings. Refund rules are separate.</p>
              </div>
              <div className="card divide-y divide-[#232329]">
                {[
                  {
                    key: 'aegis_enabled' as const,
                    title: 'Transaction Safety Proxy',
                    desc: 'Check proposed changes on a copy before applying them.',
                  },
                  {
                    key: 'fail_billing_409' as const,
                    title: 'Make billing reject the credit',
                    desc: 'Trigger mid-flight billing failure to verify automatic rollback.',
                  },
                  {
                    key: 'simulate_human_edit' as const,
                    title: 'Simulate Concurrent Human Edit',
                    desc: 'Change the order while the agent is working.',
                  },
                ].map((item) => (
                  <div key={item.key} className="px-5 py-4 flex items-center justify-between gap-4">
                    <div>
                      <div className="text-[13.5px] font-medium text-white">{item.title}</div>
                      <div className="text-[12.5px] text-[#a1a1aa]">{item.desc}</div>
                    </div>
                    <button
                      aria-label={item.title}
                      aria-pressed={config[item.key]}
                      disabled={!online || running!==null}
                      onClick={() => void updateConfig({ [item.key]: !config[item.key] })}
                      className={`btn ${config[item.key] ? 'btn-primary' : ''}`}
                    >
                      {config[item.key] ? 'Enabled' : 'Disabled'}
                    </button>
                  </div>
                ))}
                <div className="px-5 py-4 flex flex-wrap items-center justify-between gap-4">
                  <div>
                    <div className="text-[13.5px] font-medium text-white">Max Auto-Approval Amount (USD)</div>
                    <div className="text-[12.5px] text-[#a1a1aa]">Higher amounts escalate to human review with 0 live writes.</div>
                  </div>
                  <div className="flex items-center gap-2.5">
                    <input
                      type="number"
                      min={500}
                      step={500}
                      key={String(config.max_auto_usd)} defaultValue={config.max_auto_usd}
                      disabled={!online}
                      aria-label="Order approval limit in USD"
                      onBlur={(e) => {
                        if (e.target.value && e.target.validity.valid) void updateConfig({max_auto_usd: Number(e.target.value)});
                        else e.target.value=String(config.max_auto_usd);
                      }}
                      className="mono h-[34px] w-28 px-3 rounded-[7px] bg-[#0c0c0f] border border-[#34343d] text-white text-[13px]"
                    />
                    <button className="btn btn-danger" disabled={!online || running !== null} onClick={() => void resetDb()}>
                      Reset sample order
                    </button>
                  </div>
                </div>
              </div>
            </section>
          </div>
        )}
      </main>
    </div>
  );
}
