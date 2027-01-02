import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { groups as groupsApi } from '@/lib/api'

/** Every split group, archived ones included, and its name by id. */
export function useGroupNames(enabled: boolean) {
  const { data: groups } = useQuery({
    queryKey: ['groups', 'all'],
    queryFn: () => groupsApi.list(true),
    staleTime: 60_000,
    enabled,
  })
  const groupNameById = useMemo(
    () => new Map((groups ?? []).map((g) => [g.id, g.name])),
    [groups],
  )
  return { groups, groupNameById }
}
