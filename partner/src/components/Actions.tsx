import { Copy, Mail, MessageCircle, Share2 } from 'lucide-react'
import { useEffect, useState } from 'react'
import { api, errMsg } from '../api'
import { lineLabel, useApp } from '../lib/ctx'
import { money, siteLine, today } from '../lib/format'
import { ErrorBox, Field, Modal, Spinner, useAction } from './ui'

/** WhatsApp, the device share sheet, and copy: the three ways a link leaves the app. */
export function ShareBar({ whatsapp, email, message, url, pdfPath, filename }: {
  whatsapp?: string; email?: string; message: string; url?: string; pdfPath?: string; filename?: string
}) {
  const [copied, setCopied] = useState(false)
  const share = async () => {
    try {
      if (pdfPath && navigator.canShare) {
        const r = await api.get(pdfPath, { responseType: 'blob' })
        const file = new File([r.data], `${filename || 'document'}.pdf`, { type: 'application/pdf' })
        if (navigator.canShare({ files: [file] })) {
          await navigator.share({ files: [file], text: message })
          return
        }
      }
      if (navigator.share) await navigator.share({ text: message, url })
    } catch { /* user cancelled */ }
  }
  return (
    <div className="flex flex-wrap gap-2">
      {whatsapp && <a className="btn-primary" href={whatsapp} target="_blank" rel="noreferrer"><MessageCircle size={16} /> WhatsApp</a>}
      {email && <a className="btn-ghost" href={email}><Mail size={16} /> Email</a>}
      {typeof navigator !== 'undefined' && 'share' in navigator && <button className="btn-ghost" onClick={share}><Share2 size={16} /> Share</button>}
      <button className="btn-ghost" onClick={async () => { await navigator.clipboard.writeText(message); setCopied(true); setTimeout(() => setCopied(false), 1500) }}>
        <Copy size={16} /> {copied ? 'Copied' : url ? 'Copy message' : 'Copy'}
      </button>
    </div>
  )
}

export function ShareModal({ title, data, onClose, pdfPath, filename }: {
  title: string; data: { whatsapp?: string; message: string; url?: string }; onClose: () => void; pdfPath?: string; filename?: string
}) {
  return (
    <Modal title={title} onClose={onClose}>
      <pre className="mb-4 whitespace-pre-wrap rounded-lg bg-gray-50 p-3 text-sm text-gray-800">{data.message}</pre>
      <ShareBar {...data} pdfPath={pdfPath} filename={filename} />
    </Modal>
  )
}

/** Schedule a full or part delivery against an order. */
export function ScheduleDelivery({ orderId, onClose, onDone }: { orderId: string; onClose: () => void; onDone: (dn: any) => void }) {
  const { cfg, isAdmin } = useApp()
  const [order, setOrder] = useState<any>(null)
  const [qty, setQty] = useState<Record<string, number>>({})
  const [siteId, setSiteId] = useState('')
  const [planned, setPlanned] = useState(today())
  const [driverIdx, setDriverIdx] = useState(-1)
  const [adhoc, setAdhoc] = useState({ name: '', phone: '' })
  const [reg, setReg] = useState('')
  const invoiceNow = false   // terms: invoiced on delivery (11 Nov 2026)
  const [release, setRelease] = useState('')
  const [note, setNote] = useState('')
  const [customer, setCustomer] = useState<any>(null)
  const a = useAction()
  useEffect(() => {
    api.get(`/api/p/orders/${orderId}`).then(async (r) => {
      setOrder(r.data)
      const q: Record<string, number> = {}
      r.data.lines.filter((l: any) => l.kind !== 'charge').forEach((l: any) => { q[l.line_id] = l.qty_remaining })
      setQty(q)
      setCustomer((await api.get(`/api/p/customers/${r.data.customer_id}`)).data)
    })
  }, [orderId])
  if (!order) return null
  const tankLines = order.lines.filter((l: any) => l.kind !== 'charge' && l.qty_remaining > 0)
  const driver = driverIdx >= 0 ? cfg.drivers[driverIdx] : adhoc.name ? adhoc : null
  const save = () => a.run(async () => {
    const r = await api.post(`/api/p/orders/${orderId}/deliveries`, {
      lines: Object.entries(qty).filter(([, n]) => n > 0).map(([order_line_id, quantity]) => ({ order_line_id, quantity })),
      planned_date: planned, date: planned, site_id: siteId || undefined,
      driver: driver ? { name: driver.name, phone: driver.phone } : undefined,
      vehicle_reg: reg || (driverIdx >= 0 ? cfg.drivers[driverIdx].vehicle_reg : '') || '',
      invoice_now: invoiceNow, release_reason: release || undefined, note: note.trim() || undefined,
    })
    onDone(r.data)
  }, errMsg)
  const needsRelease = a.error?.startsWith('Paid R')
  return (
    <Modal title={`Schedule delivery · ${order.order_number}`} onClose={onClose} wide>
      <div className="space-y-4">
        {order.releasable_value != null && (
          <p className="rounded-lg bg-gray-50 p-2 text-sm">Paid {money(order.paid)} · already out {money(order.dispatched_value)} · can release {money(order.releasable_value)}</p>
        )}
        <div className="space-y-2">
          {tankLines.length === 0 && <p className="text-sm text-gray-500">Nothing left to deliver.</p>}
          {tankLines.map((l: any) => (
            <div key={l.line_id} className="flex items-center justify-between gap-3 rounded-lg border p-2">
              <div className="min-w-0 text-sm"><div className="font-semibold">{lineLabel(cfg, l)}</div><div className="text-xs text-gray-500">{l.qty_remaining} remaining</div></div>
              <input type="number" min={0} max={l.qty_remaining} className="input w-20" value={qty[l.line_id] ?? 0}
                onChange={(e) => setQty({ ...qty, [l.line_id]: Math.max(0, Math.min(l.qty_remaining, Number(e.target.value))) })} />
            </div>
          ))}
        </div>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Delivery site">
            <select className="input" value={siteId} onChange={(e) => setSiteId(e.target.value)}>
              <option value="">{siteLine(order.site) || 'Order default'}</option>
              {(customer?.sites || []).map((s: any) => <option key={s.site_id} value={s.site_id}>{siteLine(s)}{s.lat == null ? ' (not pinned)' : ''}</option>)}
            </select>
          </Field>
          <Field label="Planned date"><input type="date" className="input" value={planned} onChange={(e) => setPlanned(e.target.value)} /></Field>
          <Field label="Driver">
            <select className="input" value={driverIdx} onChange={(e) => setDriverIdx(Number(e.target.value))}>
              <option value={-1}>Other / later</option>
              {cfg.drivers.map((d, i) => <option key={i} value={i}>{d.name}</option>)}
            </select>
          </Field>
          {driverIdx < 0 ? (
            <div className="grid grid-cols-2 gap-2">
              <Field label="Driver name"><input className="input" value={adhoc.name} onChange={(e) => setAdhoc({ ...adhoc, name: e.target.value })} /></Field>
              <Field label="Phone"><input className="input" value={adhoc.phone} onChange={(e) => setAdhoc({ ...adhoc, phone: e.target.value })} /></Field>
            </div>
          ) : (
            <Field label="Vehicle reg"><input className="input" value={reg} placeholder={cfg.drivers[driverIdx].vehicle_reg || ''} onChange={(e) => setReg(e.target.value)} /></Field>
          )}
        </div>
        <Field label="Note on the delivery note (optional)">
          <textarea className="input" rows={2} maxLength={400} value={note} placeholder="Gate code, where to offload, who to ask for" onChange={(e) => setNote(e.target.value)} />
        </Field>
        {order.payment_basis === 'terms' && <p className="text-sm text-gray-600">Terms: the invoice is made when this delivery is marked delivered.</p>}
        {order.pay_on_delivery && <p className="text-sm text-violet-700">Pay on delivery: the driver collects at the site.</p>}
        <ErrorBox msg={a.error} />
        {needsRelease && isAdmin && (
          <Field label="Release beyond what is paid (reason)"><input className="input" value={release} onChange={(e) => setRelease(e.target.value)} placeholder="Why this goes out unpaid" /></Field>
        )}
        <div className="flex justify-end gap-2">
          <button className="btn-ghost" onClick={onClose}>Cancel</button>
          <button className="btn-primary" disabled={a.busy || tankLines.length === 0} onClick={save}>Schedule</button>
        </div>
      </div>
    </Modal>
  )
}

/** Cash, Yoco card machine or EFT (non-Xero) receipt, with editable allocation. */
export function RecordPayment({ customerId, invoiceId, orderId, defaultAmount, onClose, onDone, methods }: {
  customerId: string; invoiceId?: string; orderId?: string; defaultAmount?: number; onClose: () => void; onDone: () => void; methods?: string[]
}) {
  // EFT is always offered (Steven, 13 Nov 2026); with Xero connected it goes to Xero as a payment
  // and is matched to the bank line there
  const allowed = methods || ['eft', 'cash', 'yoco_machine']
  const [method, setMethod] = useState(allowed[0])
  const [amount, setAmount] = useState<number>(defaultAmount || 0)
  const [reference, setReference] = useState('')
  const [d, setD] = useState(today())
  const [preview, setPreview] = useState<any>(null)
  const [alloc, setAlloc] = useState<Record<string, number>>({})
  const a = useAction()
  useEffect(() => {
    if (!amount || orderId) return      // orderId: the order's tax invoice is made on save
    api.get('/api/p/payments/allocation-preview', { params: { customer_id: customerId, amount } }).then((r) => {
      setPreview(r.data)
      const m: Record<string, number> = {}
      if (invoiceId) {
        m[invoiceId] = Math.min(amount, r.data.open_invoices.find((i: any) => i._id === invoiceId)?.balance ?? amount)
      } else r.data.allocations.forEach((x: any) => { m[x.invoice_id] = x.amount })
      setAlloc(m)
    })
  }, [amount, customerId, invoiceId])
  const total = Object.values(alloc).reduce((s, v) => s + (v || 0), 0)
  const save = () => a.run(async () => {
    await api.post('/api/p/payments', {
      method, amount, reference, date: d, customer_id: customerId, ...(orderId ? { order_id: orderId } : {}),
      allocations: Object.entries(alloc).filter(([, v]) => v > 0).map(([invoice_id, amount]) => ({ invoice_id, amount })),
    })
    onDone()
  }, errMsg)
  return (
    <Modal title="Record payment" onClose={onClose}>
      <div className="space-y-3">
        <div className="flex gap-2">
          {allowed.map((m) => (
            <button key={m} className={method === m ? 'btn-dark btn-sm' : 'btn-ghost btn-sm'} onClick={() => setMethod(m)}>
              {m === 'cash' ? 'Cash' : m === 'yoco_machine' ? 'Card machine' : 'EFT'}
            </button>
          ))}
        </div>
        <div className="grid grid-cols-2 gap-3">
          <Field label="Amount"><input type="number" step="0.01" className="input" value={amount || ''} onChange={(e) => setAmount(Number(e.target.value))} /></Field>
          <Field label="Date"><input type="date" className="input" value={d} onChange={(e) => setD(e.target.value)} /></Field>
        </div>
        {method !== 'cash' && <Field label={method === 'eft' ? 'Bank reference' : 'Slip reference'}><input className="input" value={reference} onChange={(e) => setReference(e.target.value)} /></Field>}
        {orderId && <p className="text-sm text-gray-600">The tax invoice for this order is made when you save, with this payment on it.</p>}
        {preview && preview.open_invoices.length > 0 && (
          <div>
            <div className="label">Allocate to</div>
            <div className="space-y-1">
              {preview.open_invoices.map((i: any) => (
                <div key={i._id} className="flex items-center justify-between gap-2 text-sm">
                  <span className="min-w-0 truncate">{i.number} · due {money(i.balance)}</span>
                  <input type="number" step="0.01" className="input w-28" value={alloc[i._id] ?? 0}
                    onChange={(e) => setAlloc({ ...alloc, [i._id]: Number(e.target.value) })} />
                </div>
              ))}
            </div>
            {amount - total > 0.004 && <p className="mt-1 text-xs text-amber-700">{money(amount - total)} stays on the customer as credit.</p>}
            {total - amount > 0.004 && <p className="mt-1 text-xs text-red-700">Allocated more than received.</p>}
          </div>
        )}
        <ErrorBox msg={a.error} />
        <div className="flex justify-end gap-2">
          <button className="btn-ghost" onClick={onClose}>Cancel</button>
          <button className="btn-primary" disabled={a.busy || !amount || total - amount > 0.004} onClick={save}>Save</button>
        </div>
      </div>
    </Modal>
  )
}

/** Credit the customer already has (an overpayment, a cancelled order) put onto open invoices. */
export function UseCredit({ customerId, invoiceId, onClose, onDone }: { customerId: string; invoiceId?: string; onClose: () => void; onDone: () => void }) {
  const [pre, setPre] = useState<any>(null)
  const [alloc, setAlloc] = useState<Record<string, number>>({})
  const a = useAction()
  useEffect(() => {
    api.get(`/api/p/customers/${customerId}/credit`).then((r) => {
      setPre(r.data)
      const m: Record<string, number> = {}
      const one = invoiceId && r.data.open_invoices.find((i: any) => i._id === invoiceId)
      if (one) m[one._id] = Math.min(r.data.credit, one.balance)
      else r.data.allocations.forEach((x: any) => { m[x.invoice_id] = x.amount })
      setAlloc(m)
    })
  }, [customerId, invoiceId])
  if (!pre) return <Modal title="Use credit" onClose={onClose}><Spinner /></Modal>
  const total = Object.values(alloc).reduce((s, v) => s + (v || 0), 0)
  const over = pre.open_invoices.find((i: any) => (alloc[i._id] || 0) - i.balance > 0.004)
  const save = () => a.run(async () => {
    await api.post(`/api/p/customers/${customerId}/use-credit`, {
      allocations: Object.entries(alloc).filter(([, v]) => v > 0).map(([invoice_id, amount]) => ({ invoice_id, amount })),
    })
    onDone()
  }, errMsg)
  return (
    <Modal title="Use credit" onClose={onClose}>
      <div className="space-y-3">
        <p className="text-sm text-gray-600">This customer has <b>{money(pre.credit)}</b> already paid that is not on an invoice. Put it onto the invoices below. No new payment is recorded.</p>
        {pre.open_invoices.length === 0
          ? <p className="text-sm text-amber-700">There is no open invoice to put the credit on.</p>
          : <div>
            <div className="label">Put credit onto</div>
            <div className="space-y-1">
              {pre.open_invoices.map((i: any) => (
                <div key={i._id} className="flex items-center justify-between gap-2 text-sm">
                  <span className="min-w-0 truncate">{i.number} · owes {money(i.balance)}</span>
                  <input type="number" step="0.01" min={0} className="input w-28" value={alloc[i._id] ?? 0}
                    onChange={(e) => setAlloc({ ...alloc, [i._id]: Number(e.target.value) })} />
                </div>
              ))}
            </div>
            {pre.credit - total > 0.004 && total > 0 && <p className="mt-1 text-xs text-amber-700">{money(pre.credit - total)} stays on the customer as credit.</p>}
            {total - pre.credit > 0.004 && <p className="mt-1 text-xs text-red-700">More than the credit available.</p>}
            {over && <p className="mt-1 text-xs text-red-700">{over.number} only owes {money(over.balance)}.</p>}
          </div>}
        <ErrorBox msg={a.error} />
        <div className="flex justify-end gap-2">
          <button className="btn-ghost" onClick={onClose}>Cancel</button>
          <button className="btn-primary" disabled={a.busy || total <= 0.004 || total - pre.credit > 0.004 || !!over} onClick={save}>Use {money(Math.min(total, pre.credit))} credit</button>
        </div>
      </div>
    </Modal>
  )
}

/** Pay link, then WhatsApp. */
export function PayLinkModal({ invoiceId, onClose }: { invoiceId: string; onClose: () => void }) {
  const [data, setData] = useState<any>(null)
  const [err, setErr] = useState<string | null>(null)
  useEffect(() => {
    api.post(`/api/p/invoices/${invoiceId}/pay-link`).then((r) => setData(r.data)).catch((e) => setErr(errMsg(e)))
  }, [invoiceId])
  if (err) return <Modal title="Pay link" onClose={onClose}><ErrorBox msg={err} /></Modal>
  if (!data) return null
  return <ShareModal title="Send pay link" data={data} onClose={onClose} />
}

export async function sendToDriver(dnId: string): Promise<any> {
  const r = await api.post(`/api/p/deliveries/${dnId}/send-to-driver`, {})
  return r.data
}

/** Mark a delivery as done from the dashboard, the order or the delivery: who received it and,
 * when the driver did not use the driver link, an optional photo of the signed note. On a pay on
 * delivery note what was collected is recorded first (the server will not complete it before). */
export function MarkDelivered({ dn, onClose, onDone }: {
  dn: { _id: string; dn_number?: string; collect_amount?: number | null; collected?: boolean }
  onClose: () => void; onDone: () => void
}) {
  const needsCollection = (dn.collect_amount || 0) > 0.004 && !dn.collected
  const [name, setName] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [method, setMethod] = useState('cash')
  const [amt, setAmt] = useState<number>(dn.collect_amount || 0)
  const [ref, setRef] = useState('')
  const [reason, setReason] = useState('')
  const a = useAction()
  const save = () => a.run(async () => {
    if (needsCollection) {
      await api.post(`/api/p/deliveries/${dn._id}/collection`, { method, amount: amt, reference: ref, reason })
    }
    const fd = new FormData()
    fd.append('receiver_name', name)
    if (file) fd.append('file', file)
    await api.post(`/api/p/deliveries/${dn._id}/pod`, fd)
    onDone()
  }, errMsg)
  return (
    <Modal title={`Mark delivered${dn.dn_number ? ` · ${dn.dn_number}` : ''}`} onClose={onClose}>
      <div className="space-y-3">
        {needsCollection && <>
          <div className="text-sm font-semibold">Collect {money(dn.collect_amount || 0)} on delivery: what happened?</div>
          <div className="flex flex-wrap gap-2">{[['cash', 'Cash'], ['yoco_machine', 'Card machine'], ['not_collected', 'Not collected']].map(([k, l]) =>
            <button key={k} className={method === k ? 'btn-dark btn-sm' : 'btn-ghost btn-sm'} onClick={() => setMethod(k)}>{l}</button>)}</div>
          {(method === 'cash' || method === 'yoco_machine') && <Field label="Amount"><input type="number" className="input" value={amt} onChange={(e) => setAmt(Number(e.target.value))} /></Field>}
          {method === 'yoco_machine' && <Field label="Slip reference"><input className="input" value={ref} onChange={(e) => setRef(e.target.value)} /></Field>}
          {method === 'not_collected' && <Field label="Why"><input className="input" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>}
        </>}
        <Field label="Received by"><input className="input" value={name} onChange={(e) => setName(e.target.value)} placeholder="Name of the person who took the tanks" /></Field>
        <Field label="Photo of the signed delivery note (optional)"><input type="file" accept="image/*" capture="environment" className="input" onChange={(e) => setFile(e.target.files?.[0] || null)} /></Field>
        <ErrorBox msg={a.error} />
        <div className="flex justify-end"><button className="btn-primary" disabled={a.busy} onClick={save}>Mark delivered</button></div>
      </div>
    </Modal>
  )
}

/** Pick up orders: the customer took the tanks at the factory. Everything still to go goes out on
 * one delivery note, delivered at once. Not paid yet on a pay-first order: say why it is released. */
export function MarkCollected({ orderId, onClose, onDone }: { orderId: string; onClose: () => void; onDone: () => void }) {
  const [name, setName] = useState('')
  const [reason, setReason] = useState('')
  const [needReason, setNeedReason] = useState(false)
  const a = useAction()
  const save = () => a.run(async () => {
    try {
      await api.post(`/api/p/orders/${orderId}/collected`, { receiver_name: name, release_reason: reason || undefined })
      onDone()
    } catch (e) {
      const m = errMsg(e)
      if (/release|paid/i.test(m)) setNeedReason(true)
      throw e
    }
  }, errMsg)
  return (
    <Modal title="Mark collected" onClose={onClose}>
      <div className="space-y-3">
        <p className="text-sm text-gray-600">All tanks still on this order are collected at the factory now.</p>
        <Field label="Collected by"><input className="input" value={name} onChange={(e) => setName(e.target.value)} placeholder="Name of the person who took the tanks" /></Field>
        {needReason && <Field label="Not fully paid: why release the tanks?"><input className="input" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>}
        <ErrorBox msg={a.error} />
        <div className="flex justify-end"><button className="btn-primary" disabled={a.busy} onClick={save}>Mark collected</button></div>
      </div>
    </Modal>
  )
}
