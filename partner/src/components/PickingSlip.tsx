import { Printer } from 'lucide-react'
import { useEffect, useState } from 'react'
import { api, errMsg } from '../api'
import { useApp } from '../lib/ctx'
import { date } from '../lib/format'
import { ErrorBox, Modal, Spinner } from './ui'

const tel = (p?: string) => {
  const x = (p || '').replace(/\s/g, '')
  return /^\+27\d{9}$/.test(x) ? `0${x.slice(3, 5)} ${x.slice(5, 8)} ${x.slice(8)}` : (p || '')
}

/** One picking slip for the orders ticked on the board (Steven, 3 Dec 2026: "nominate orders and
 *  Makx can supply me an total picking slip ... the order numbers, stock and delivery address
 *  Printable"). On top the tanks added up against stock, then each order with its tanks and
 *  where they go. Nothing is saved: it is a print of what the orders need right now. */
export default function PickingSlip({ orderIds, onClose }: { orderIds: string[]; onClose: () => void }) {
  const { brand } = useApp()
  const [slip, setSlip] = useState<any>(null)
  const [err, setErr] = useState<string | null>(null)
  useEffect(() => {
    api.post('/api/p/dashboard/picking-slip', { order_ids: orderIds }).then((r) => setSlip(r.data)).catch((e) => setErr(errMsg(e)))
  }, []) // eslint-disable-line

  const day = new Date().toLocaleDateString('en-ZA', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' })
  const title = `${brand.display_name} picking slip, ${day}`
  const plural = (n: number, w: string) => `${n} ${w}${n === 1 ? '' : 's'}`
  const where = (o: any): string[] => (o.collect ? ['Collected at the factory']
    : [[o.site, o.address, o.town].filter(Boolean).join(', ') || 'No delivery address on the order'])
  const who = (o: any): string[] => [
    [o.contact_person && o.contact_person.toLowerCase() !== o.customer.toLowerCase() ? o.contact_person : '', tel(o.phone) ? `Tel ${tel(o.phone)}` : ''].filter(Boolean).join(', '),
    o.site_contact ? `Site contact: ${o.site_contact}` : '',
    o.directions ? `Directions: ${o.directions}` : '',
    ...o.delivery_notes.map((d: any) => [d.dn_number, d.planned_date ? `planned ${date(d.planned_date)}` : '', d.note ? `Note: ${d.note}` : ''].filter(Boolean).join(', ')),
    o.requested_date ? `Requested for ${date(o.requested_date)}` : '',
  ].filter(Boolean)

  const print = () => {
    if (!slip) return
    const esc = (x: any) => String(x ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' } as any)[c])
    const totals = slip.totals.map((t: any) => `<tr><td class="box"></td><td class="qty">${t.qty}</td><td>${esc(t.label)}</td>
      <td class="num">${t.in_stock}</td><td class="num">${t.short ? `<b>${t.short} short</b>` : ''}</td></tr>`).join('')
    const orders = slip.orders.map((o: any) => `<div class="order">
      <div class="head"><span class="no">${esc(o.order_number)}</span> ${esc(o.customer)}${o.customer_ref ? ` <span class="ref">(their order ${esc(o.customer_ref)})</span>` : ''}</div>
      <div class="addr"><b>${o.collect ? '' : 'Deliver to: '}${esc(where(o)[0])}</b>${who(o).map((x) => `<br>${esc(x)}`).join('')}</div>
      <table>${o.lines.map((l: any) => `<tr><td class="box"></td><td class="qty">${l.qty}</td><td>${esc(l.label)}</td></tr>`).join('')}</table>
    </div>`).join('')
    const w = window.open('', '_blank', 'width=820,height=1000')
    if (!w) return
    w.document.write(`<!doctype html><html><head><meta charset="utf-8"><title>${esc(title)}</title><style>
      body{font-family:Arial,Helvetica,sans-serif;color:#000;margin:28px;font-size:14px}
      h1{font-size:22px;margin:0 0 4px} .sub{margin:0 0 16px;font-size:14px}
      h2{font-size:15px;margin:18px 0 6px;text-transform:uppercase;letter-spacing:.04em}
      table{width:100%;border-collapse:collapse} td,th{border-bottom:1px solid #999;padding:8px;vertical-align:middle;font-size:16px;font-weight:bold;text-align:left}
      th{font-size:12px;text-transform:uppercase} td.box{width:24px} td.box:before{content:"";display:inline-block;width:18px;height:18px;border:2px solid #000}
      td.qty{width:44px;font-size:20px} td.num,th.num{width:90px;text-align:right;font-weight:normal} td.num b{font-weight:bold}
      .order{border:1.5px solid #000;border-radius:6px;padding:10px 12px;margin:0 0 12px;page-break-inside:avoid;break-inside:avoid}
      .head{font-size:17px;font-weight:bold} .no{display:inline-block;margin-right:8px} .ref{font-weight:normal;font-size:13px}
      .addr{margin:4px 0 6px;font-size:14px;line-height:1.45} .order table td{font-size:15px;padding:6px 8px} .order tr:last-child td{border-bottom:0}
      .sign{margin-top:26px;display:flex;gap:28px;font-size:14px} .sign div{flex:1;border-top:1px solid #000;padding-top:4px}
      @page{size:A4;margin:14mm}</style></head><body>
      <h1>${esc(title)}</h1><p class="sub">${esc(plural(slip.orders.length, 'order'))}, ${esc(plural(slip.tanks, 'tank'))}</p>
      <h2>Total to pick</h2>
      <table><tr><th></th><th>Qty</th><th>Tank</th><th class="num">In stock</th><th class="num"></th></tr>${totals}</table>
      <h2>By order</h2>${orders}
      <div class="sign"><div>Picked by</div><div>Checked by</div><div>Date</div></div>
      <script>window.onload=function(){window.print()}<\/script></body></html>`)
    w.document.close()
  }

  const short = slip ? slip.totals.filter((t: any) => t.short > 0) : []
  return (
    <Modal title="Picking slip" onClose={onClose} wide>
      <ErrorBox msg={err} />
      {!slip && !err && <Spinner />}
      {slip && slip.orders.length === 0 && <div className="text-sm text-gray-600">Nothing is left to pick on the orders you ticked.</div>}
      {slip && slip.orders.length > 0 && (
        <>
          <div className="mb-3 text-sm text-gray-600">{plural(slip.orders.length, 'order')}, {plural(slip.tanks, 'tank')}. Tanks already on the road or delivered are left off.</div>
          <div className="label">Total to pick</div>
          <div className="mb-4 overflow-hidden rounded-lg border">
            <table className="min-w-full text-sm">
              <thead className="bg-gray-50 text-xs uppercase text-gray-500"><tr><th className="px-3 py-1.5 text-left">Qty</th><th className="px-3 py-1.5 text-left">Tank</th><th className="px-3 py-1.5 text-right">In stock</th><th /></tr></thead>
              <tbody>
                {slip.totals.map((t: any) => (
                  <tr key={`${t.tank_type}-${t.colour}-${t.grade}`} className="border-t">
                    <td className="px-3 py-1.5 font-bold tabular-nums">{t.qty}</td><td className="px-3 py-1.5">{t.label}</td>
                    <td className="px-3 py-1.5 text-right tabular-nums">{t.in_stock}</td>
                    <td className="px-3 py-1.5 text-right font-semibold text-red-700">{t.short ? `${t.short} short` : ''}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="label">By order</div>
          <div className="mb-4 max-h-[38vh] space-y-2 overflow-auto">
            {slip.orders.map((o: any) => (
              <div key={o._id} className="rounded-lg border p-2.5 text-sm">
                <div className="font-semibold text-brand-dark">{o.order_number} · {o.customer}{o.customer_ref ? <span className="font-normal text-gray-500"> (their order {o.customer_ref})</span> : null}</div>
                <div className="text-gray-700">{where(o)[0]}</div>
                {who(o).map((x, i) => <div key={i} className="text-xs text-gray-500">{x}</div>)}
                <div className="mt-1">{o.lines.map((l: any, i: number) => <div key={i}><b className="tabular-nums">{l.qty}</b> x {l.label}</div>)}</div>
              </div>
            ))}
          </div>
          {short.length > 0 && <div className="mb-3 rounded-lg bg-red-50 p-2.5 text-sm text-red-800">Not enough in stock for: {short.map((t: any) => `${t.label} (${t.short} short)`).join(', ')}.</div>}
        </>
      )}
      {slip && slip.skipped.length > 0 && <div className="mb-3 text-xs text-gray-500">Left off, nothing to pick: {slip.skipped.join(', ')}.</div>}
      <div className="flex flex-wrap gap-2">
        <button className="btn-primary" disabled={!slip || slip.orders.length === 0} onClick={print}><Printer size={16} /> Print</button>
        <button className="btn-ghost" onClick={onClose}>Close</button>
      </div>
    </Modal>
  )
}
