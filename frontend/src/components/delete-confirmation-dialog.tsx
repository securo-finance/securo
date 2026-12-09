import { useTranslation } from 'react-i18next'
import { Trash2 } from 'lucide-react'

import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'

type DeleteConfirmationDialogProps = {
  open: boolean
  title: string
  description: string
  isPending: boolean
  onClose: () => void
  onCancel?: () => void
  onConfirm: () => void
  /** Confirm button text, for an action that removes something without deleting it. */
  confirmLabel?: string
}

export function DeleteConfirmationDialog({
  open,
  title,
  description,
  isPending,
  onClose,
  onCancel = onClose,
  onConfirm,
  confirmLabel,
}: DeleteConfirmationDialogProps) {
  const { t } = useTranslation()

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && !isPending) onClose()
      }}
    >
      <DialogContent className="sm:max-w-md" showCloseButton={!isPending}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" className="border-muted-foreground" onClick={onCancel} disabled={isPending}>
            {t('common.cancel')}
          </Button>
          <Button variant="destructive" className="text-foreground dark:bg-destructive dark:text-background dark:hover:bg-destructive/90" onClick={onConfirm} disabled={isPending}>
            <Trash2 size={14} className="me-1" />
            {confirmLabel ?? t('common.delete')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
