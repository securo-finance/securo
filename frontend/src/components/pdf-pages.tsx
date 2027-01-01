import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { GlobalWorkerOptions, getDocument } from 'pdfjs-dist'

GlobalWorkerOptions.workerSrc = new URL('pdfjs-dist/build/pdf.worker.mjs', import.meta.url).href

/** Sharp enough to zoom into on a phone, without a canvas too big for it. */
const WIDTH = 1600

/**
 * A PDF drawn page by page, for browsers that can't show one inside a page
 * (Android's). Default export: it is loaded only when one of those needs it.
 */
export default function PdfPages({ url, title }: { url: string; title: string }) {
  const { t } = useTranslation()
  const holder = useRef<HTMLDivElement>(null)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    let gone = false
    const loading = getDocument({ url })
    const draw = async () => {
      const pdf = await loading.promise
      for (let number = 1; number <= pdf.numPages && !gone; number += 1) {
        const page = await pdf.getPage(number)
        const viewport = page.getViewport({ scale: WIDTH / page.getViewport({ scale: 1 }).width })
        const canvas = window.document.createElement('canvas')
        canvas.width = viewport.width
        canvas.height = viewport.height
        canvas.className = 'block w-full'
        await page.render({ canvas, viewport }).promise
        if (!gone) holder.current?.append(canvas)
      }
    }
    const node = holder.current
    draw().catch(() => !gone && setFailed(true))
    return () => {
      gone = true
      node?.replaceChildren()
      void loading.destroy()
    }
  }, [url])

  if (failed) {
    return (
      <p role="alert" className="p-10 text-center text-sm text-neutral-600">
        {t('invoices.documents.cannotPreview')}
      </p>
    )
  }
  return <div ref={holder} role="img" aria-label={title} className="min-h-[60vh]" />
}
