import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api } from "../api/client.ts";
import { t } from "../i18n/index.ts";

// The memory-limit field of the server create forms: the new-server wizard and
// the Modpack tab. Both creates take the limit with the rule of the Settings
// tab (ServerDetailPage.tsx): it rides the `config` blob as a reserved key and
// is optional.
const MEMORY_LIMIT_FLOOR_MIB = 512;
const MEMORY_LIMIT_DEFAULT_CEILING_MIB = 1024 * 1024;

// A non-blank input is valid only as a whole number within range; blank is
// always allowed (the key is omitted, so the server gets the operator default,
// else runs under the operator max, else with no limit). The operator's max,
// when set, is the ceiling.
function memoryLimitValid(value: string, ceiling: number): boolean {
  if (value.trim() === "") {
    return true;
  }
  const parsed = Number(value);
  return (
    Number.isInteger(parsed) &&
    parsed >= MEMORY_LIMIT_FLOOR_MIB &&
    parsed <= ceiling
  );
}

export interface MemoryLimit {
  /** The field's text: blank is unset. */
  value: string;
  /** Whether the create may be sent with it. */
  ok: boolean;
  setValue: (value: string) => void;
  placeholder: string;
  hint: string;
  range: string;
}

/** The field's state, with the operator's knobs from `/meta`. */
export function useMemoryLimit(): MemoryLimit {
  const metaQuery = useQuery({
    queryKey: ["meta"],
    queryFn: ({ signal }) => api.get("/api/meta", { signal }),
  });
  const defaultMemoryLimitMb: number | null =
    typeof metaQuery.data?.default_memory_limit_mb === "number"
      ? metaQuery.data.default_memory_limit_mb
      : null;
  const operatorMaxMemoryLimitMb: number | null =
    typeof metaQuery.data?.max_memory_limit_mb === "number"
      ? metaQuery.data.max_memory_limit_mb
      : null;
  const maxMemoryLimitMb: number =
    operatorMaxMemoryLimitMb ?? MEMORY_LIMIT_DEFAULT_CEILING_MIB;
  // What a blank field does at create: it takes the operator default when one
  // is set, else it runs under the operator max, else with no limit. The
  // placeholder, hint and range error say which; the last two cases use the
  // Settings tab's texts.
  const blankText =
    defaultMemoryLimitMb !== null
      ? {
          placeholder: t("serverCreate.memoryLimitDefault"),
          hint: t("serverCreate.memoryLimitHint"),
          // The range error names the operator max when one is set, since it is
          // the ceiling the value is checked against.
          range:
            operatorMaxMemoryLimitMb !== null
              ? t("serverDetail.settings.memoryLimitRangeMax", {
                  max: operatorMaxMemoryLimitMb,
                })
              : t("serverCreate.memoryLimitRange"),
        }
      : operatorMaxMemoryLimitMb !== null
        ? {
            placeholder: t("serverDetail.settings.memoryLimitPlaceholderMax", {
              max: operatorMaxMemoryLimitMb,
            }),
            hint: t("serverDetail.settings.memoryLimitHintMax", {
              max: operatorMaxMemoryLimitMb,
            }),
            range: t("serverDetail.settings.memoryLimitRangeMax", {
              max: operatorMaxMemoryLimitMb,
            }),
          }
        : {
            placeholder: t(
              "serverDetail.settings.memoryLimitPlaceholderNoLimit",
            ),
            hint: t("serverDetail.settings.memoryLimitHintNoLimit"),
            range: t("serverDetail.settings.memoryLimitRangeNoLimit"),
          };

  const [value, setValue] = useState("");
  // Pre-fill the field with the operator default when the meta response arrives
  // and the user has not yet typed a value.
  const [touched, setTouched] = useState(false);
  useEffect(() => {
    if (defaultMemoryLimitMb !== null && !touched) {
      setValue(String(defaultMemoryLimitMb));
    }
  }, [defaultMemoryLimitMb, touched]);

  return {
    value,
    ok: memoryLimitValid(value, maxMemoryLimitMb),
    setValue: (next: string) => {
      setTouched(true);
      setValue(next);
    },
    ...blankText,
  };
}

export function MemoryLimitField({
  id,
  limit,
}: {
  id: string;
  limit: MemoryLimit;
}) {
  return (
    <div className="field">
      <label htmlFor={id}>{t("serverCreate.memoryLimitLabel")}</label>
      <input
        id={id}
        type="number"
        value={limit.value}
        placeholder={limit.placeholder}
        onChange={(e) => limit.setValue(e.target.value)}
      />
      {limit.ok ? (
        <div className="hint">{limit.hint}</div>
      ) : (
        <div className="error" role="alert">
          {limit.range}
        </div>
      )}
    </div>
  );
}
