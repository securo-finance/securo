import { useMemo } from 'react'
import { useTranslation } from 'react-i18next'

import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { countryName } from '@/lib/country-name'

/** ISO 3166-1 alpha-2, as assigned. The names come from the browser. */
const CODES =
  'AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ ' +
  'CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR ' +
  'GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP ' +
  'KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT ' +
  'MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW ' +
  'SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ ' +
  'UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW'

/** Any country but the ones left out, by its name in the person's language. */
export function CountrySelect({
  id,
  value,
  without = [],
  onChange,
  ...aria
}: {
  id: string
  value: string
  without?: string[]
  onChange: (code: string) => void
  'aria-describedby'?: string
  'aria-invalid'?: boolean
}) {
  const { t, i18n } = useTranslation()
  const left = without.join()
  const countries = useMemo(
    () =>
      CODES.split(' ')
        .filter((code) => !left.split(',').includes(code))
        .map((code) => ({ code, name: countryName(code, i18n.language) }))
        .sort((a, b) => a.name.localeCompare(b.name, i18n.language)),
    [i18n.language, left],
  )
  return (
    <Select value={value || undefined} onValueChange={onChange}>
      <SelectTrigger {...aria} id={id} className="w-full max-sm:h-11!">
        <SelectValue placeholder={t('accounts.selectCountry')} />
      </SelectTrigger>
      <SelectContent>
        {countries.map(({ code, name }) => (
          <SelectItem key={code} value={code}>
            {name}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
