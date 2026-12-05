import React from "react";

const TONE_GRADIENTS = {
    accent: {
        background: "linear-gradient(135deg, #1B3B6F 0%, #2C528F 100%)",
        shadow: "0 8px 20px -6px rgba(27, 59, 111, 0.36)",
    },
    blue: {
        background: "linear-gradient(135deg, #1B3B6F 0%, #2C528F 100%)",
        shadow: "0 8px 20px -6px rgba(27, 59, 111, 0.36)",
    },
    warning: {
        background: "linear-gradient(135deg, #E86A4A 0%, #F08A6E 100%)",
        shadow: "0 8px 20px -6px rgba(232, 106, 74, 0.36)",
    },
    success: {
        background: "linear-gradient(135deg, #246A68 0%, #388886 100%)",
        shadow: "0 8px 20px -6px rgba(36, 106, 104, 0.34)",
    },
    neutral: {
        background: "linear-gradient(135deg, #2B4570 0%, #446291 100%)",
        shadow: "0 8px 20px -6px rgba(43, 69, 112, 0.34)",
    },
    indigo: {
        background: "linear-gradient(135deg, #2B4570 0%, #446291 100%)",
        shadow: "0 8px 20px -6px rgba(43, 69, 112, 0.34)",
    },
    danger: {
        background: "linear-gradient(135deg, #C84B4B 0%, #DF6E6E 100%)",
        shadow: "0 8px 20px -6px rgba(200, 75, 75, 0.34)",
    },
};

export function KpiCard({
    label,
    value,
    icon: Icon,
    tone = "accent",
    trend,
    context,
    liveDot = false,
    active = false,
    onClick,
}) {
    const stylePreset = TONE_GRADIENTS[tone] || TONE_GRADIENTS.accent;
    const Component = onClick ? "button" : "div";

    return (
        <Component
            type={onClick ? "button" : undefined}
            onClick={onClick}
            className={`relative overflow-hidden rounded-[10px] p-5 min-h-[118px] flex flex-col justify-between text-left w-full transition-theme hover:-translate-y-[2px] ${onClick ? "cursor-pointer btn-press focus-ring" : ""}`}
            style={{
                background: stylePreset.background,
                boxShadow: active
                    ? `0 0 0 3px rgba(255,255,255,0.9), 0 0 0 5px #4F46E5, ${stylePreset.shadow}`
                    : stylePreset.shadow,
            }}
        >
            {/* Sculpted translucent background icon artwork (unique per card icon) */}
            {Icon && (
                <div className="pointer-events-none select-none" aria-hidden="true">
                    <div
                        className="absolute -right-5 -bottom-6 size-28 rounded-full"
                        style={{ background: "rgba(255, 255, 255, 0.12)" }}
                    />
                    <Icon
                        className="absolute -right-2 -bottom-4 size-24 -rotate-12"
                        style={{ color: "rgba(255, 255, 255, 0.14)" }}
                        strokeWidth={1.5}
                    />
                    <Icon
                        className="absolute right-2 -bottom-2 size-20 -rotate-12"
                        style={{ color: "rgba(255, 255, 255, 0.24)" }}
                        strokeWidth={1.75}
                    />
                </div>
            )}

            {/* Foreground text */}
            <div className="relative z-10 max-w-[78%]">
                <div className="text-[13px] font-medium text-white/90 tracking-tight truncate">
                    {label}
                </div>

                <div className="flex items-baseline gap-2 mt-1.5">
                    <span className="font-mono-nums text-[30px] font-bold text-white tracking-tight leading-none">
                        {value}
                    </span>
                    {liveDot && (
                        <span className="size-2 rounded-full bg-white animate-pulse shrink-0" />
                    )}
                </div>

                {(trend || context) && (
                    <div className="flex items-center gap-2 mt-3 flex-wrap">
                        {trend && (
                            <span className="font-mono-nums text-[11px] font-semibold px-2 py-0.5 rounded-md bg-white/20 text-white backdrop-blur-[2px] inline-flex items-center leading-none shrink-0">
                                {trend}
                            </span>
                        )}
                        {context && (
                            <span className="text-[12px] font-medium text-white/80 truncate">
                                {context}
                            </span>
                        )}
                    </div>
                )}
            </div>
        </Component>
    );
}
