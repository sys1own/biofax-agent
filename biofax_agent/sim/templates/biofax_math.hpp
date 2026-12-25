// Biofax verified total-function math primitives (C++20, header-only, standard library only).
//
// Mirrors `biofax_agent/sim/portable_math.py` (Python) and `hybrid_eval.rs` (Rust) op for op. Every function returns a finite
// double or throws `biofax_math::MathError` with one of six typed codes; NaN / Inf never escape and nothing aborts.
// Build with `-ffp-contract=off -fno-fast-math` (the bundle's flags) so the arithmetic is bit-reproducible.
#pragma once

#include <cmath>
#include <cstdio>
#include <cstddef>
#include <string>
#include <vector>

namespace biofax_math {

enum class MathErrorCode { DivisionByZero, DomainViolation, Overflow, NonFinite, PrecisionCollapse, UnsupportedOperator };

inline const char* code_name(MathErrorCode c) {
    switch (c) {
        case MathErrorCode::DivisionByZero: return "DivisionByZero";
        case MathErrorCode::DomainViolation: return "DomainViolation";
        case MathErrorCode::Overflow: return "Overflow";
        case MathErrorCode::NonFinite: return "NonFinite";
        case MathErrorCode::PrecisionCollapse: return "PrecisionCollapse";
        case MathErrorCode::UnsupportedOperator: return "UnsupportedOperator";
    }
    return "NonFinite";
}

struct MathError {
    MathErrorCode code;
    std::string op;
    std::string detail;
    bool escalatable;  // Overflow / PrecisionCollapse may be retried in the arbitrary-precision ball oracle (Python control plane)
    MathError(MathErrorCode c, std::string o, std::string d)
        : code(c), op(std::move(o)), detail(std::move(d)), escalatable(c == MathErrorCode::Overflow || c == MathErrorCode::PrecisionCollapse) {}
};

inline constexpr double BRANCH_POINT = -0.36787944117144233;  // nearest double to -1/e
inline constexpr double BRANCH_PROXIMITY_TOL = 1e-6;
inline constexpr double LAMBERT_ABS_TOL = 1e-13;
inline constexpr double LAMBERT_REL_TOL = 1e-12;
inline constexpr int LAMBERT_MAX_ITER = 64;
inline constexpr int MAX_DEPTH = 64;
inline constexpr double THIELE_TAYLOR_BELOW = 0.1;  // the closed form cancels catastrophically below ~0.1; the Taylor series is exact to 7e-16 there

inline std::string repr(double x) {
    char buf[40];
    std::snprintf(buf, sizeof buf, "%.17g", x);
    return buf;
}

inline double fin(const std::string& op, double x) {
    if (std::isnan(x)) throw MathError(MathErrorCode::NonFinite, op, "result is NaN");
    if (std::isinf(x)) throw MathError(MathErrorCode::Overflow, op, "result overflows a finite double");
    return x;
}

// op -> arity range (a verbatim copy of schemas.math_ops.MATH_OP_REGISTRY); false for an unknown operator.
inline bool arity(const std::string& op, size_t& lo, size_t& hi) {
    if (op == "const" || op == "var") { lo = hi = 0; return true; }
    if (op == "add" || op == "mul" || op == "min" || op == "max" || op == "logsumexp") { lo = 2; hi = 64; return true; }
    if (op == "sub" || op == "div" || op == "pow" || op == "hypot") { lo = hi = 2; return true; }
    for (const char* u : {"neg", "exp", "ln", "sqrt", "asinh", "abs", "expm1", "log1p", "acosh", "atanh", "erf", "erfc", "thiele_eta", "lambert_w0"})
        if (op == u) { lo = hi = 1; return true; }
    return false;
}

// Thiele-modulus effectiveness factor: Taylor below 0.1, exact asymptote above 20 (no 0/0, no sinh overflow).
inline double thiele_eta(double phi) {
    const double a = std::fabs(phi);
    if (a < THIELE_TAYLOR_BELOW) {
        const double p2 = a * a, p4 = p2 * p2, p6 = p4 * p2, p8 = p4 * p4;
        return 1.0 - p2 / 15.0 + 2.0 * p4 / 315.0 - p6 / 1575.0 + 2.0 * p8 / 31185.0;
    }
    if (a > 20.0) return 3.0 / a - 3.0 / (a * a);
    return 3.0 / a * (1.0 / std::tanh(a) - 1.0 / a);
}

inline double lambert_initial(double z) {
    if (z < -0.3) {
        const double p = std::sqrt(std::fmax(0.0, 2.0 * (2.718281828459045 * z + 1.0)));
        return -1.0 + p - p * p / 3.0 + 11.0 / 72.0 * p * p * p;
    }
    if (z < 3.0) {
        const double l1 = std::log1p(z);
        return l1 * (1.0 - std::log1p(l1) / (2.0 + l1));
    }
    const double l1 = std::log(z), l2 = std::log(l1);
    return l1 - l2 + l2 / l1;
}

// Principal Lambert W: Halley iteration ALWAYS followed by the forward-residual check |w e^w - z| <= abs + rel*|z|.
inline double lambert_w0(double z) {
    const std::string op = "lambert_w0";
    if (z < BRANCH_POINT) throw MathError(MathErrorCode::DomainViolation, op, "z=" + repr(z) + " < -1/e: W0 is not real");
    if (std::fabs(z - BRANCH_POINT) <= BRANCH_PROXIMITY_TOL)
        throw MathError(MathErrorCode::PrecisionCollapse, op, "z is within 1e-6 of the branch point -1/e (dW/dz is singular)");
    if (z == 0.0) return 0.0;
    double w = lambert_initial(z);
    for (int it = 0; it < LAMBERT_MAX_ITER; ++it) {
        const double ew = std::exp(w);
        const double f = w * ew - z;
        const double wp1 = w + 1.0;
        const double den = ew * wp1 - (w + 2.0) * f / (2.0 * wp1);
        if (den == 0.0 || std::isnan(den)) throw MathError(MathErrorCode::PrecisionCollapse, op, "Halley denominator vanished");
        const double dw = f / den;
        w = w - dw;
        if (!std::isfinite(w)) throw MathError(MathErrorCode::PrecisionCollapse, op, "Halley iterate left the finite range");
        if (std::fabs(dw) <= 1e-15 * std::fabs(w)) break;
    }
    const double resid = std::fabs(w * std::exp(w) - z);
    if (!(resid <= LAMBERT_ABS_TOL + LAMBERT_REL_TOL * std::fabs(z)))
        throw MathError(MathErrorCode::PrecisionCollapse, op, "forward residual " + repr(resid) + " exceeds tolerance (verify-by-inversion failed)");
    return w;
}

inline double logsumexp(const std::vector<double>& xs) {
    double m = xs[0];
    for (double x : xs) m = std::fmax(m, x);
    double s = 0.0;
    for (double x : xs) s += std::exp(x - m);
    return m + std::log(s);
}

inline double pow_checked(double x, double y) {
    if (x < 0.0 && y != std::floor(y))
        throw MathError(MathErrorCode::DomainViolation, "pow", "negative base " + repr(x) + " needs an integer exponent (got " + repr(y) + ")");
    if (x == 0.0) {
        if (y < 0.0) throw MathError(MathErrorCode::DivisionByZero, "pow", "0 raised to a negative exponent");
        if (y == 0.0) throw MathError(MathErrorCode::DomainViolation, "pow", "0^0 is undefined");
    }
    return fin("pow", std::pow(x, y));
}

inline double unary(const std::string& op, double x) {
    auto dom = [&](const std::string& d) { throw MathError(MathErrorCode::DomainViolation, op, d); };
    double v = 0.0;
    if (op == "neg") v = -x;
    else if (op == "exp") v = std::exp(x);
    else if (op == "ln") { if (x <= 0.0) dom("ln(" + repr(x) + ") needs x > 0"); v = std::log(x); }
    else if (op == "sqrt") { if (x < 0.0) dom("sqrt(" + repr(x) + ") needs x >= 0"); v = std::sqrt(x); }
    else if (op == "asinh") v = std::asinh(x);
    else if (op == "abs") v = std::fabs(x);
    else if (op == "expm1") v = std::expm1(x);
    else if (op == "log1p") { if (x <= -1.0) dom("log1p(" + repr(x) + ") needs x > -1"); v = std::log1p(x); }
    else if (op == "acosh") { if (x < 1.0) dom("acosh(" + repr(x) + ") needs x >= 1"); v = std::acosh(x); }
    else if (op == "atanh") { if (!(-1.0 < x && x < 1.0)) dom("atanh(" + repr(x) + ") needs |x| < 1"); v = std::atanh(x); }
    else if (op == "erf") v = std::erf(x);
    else if (op == "erfc") v = std::erfc(x);
    else if (op == "thiele_eta") v = thiele_eta(x);
    else if (op == "lambert_w0") v = lambert_w0(x);
    else throw MathError(MathErrorCode::UnsupportedOperator, op, "unsupported operator '" + op + "'");
    return fin(op, v);
}

// Combine already-evaluated operands of a non-leaf registry operator (arity already checked by the caller).
inline double combine(const std::string& op, const std::vector<double>& vals) {
    if (op == "add" || op == "mul" || op == "min" || op == "max") {
        double acc = vals[0];
        for (size_t i = 1; i < vals.size(); ++i) {
            const double y = vals[i];
            if (op == "add") acc = fin(op, acc + y);
            else if (op == "mul") acc = fin(op, acc * y);
            else if (op == "min") acc = std::fmin(acc, y);
            else acc = std::fmax(acc, y);
        }
        return acc;
    }
    if (op == "sub") return fin(op, vals[0] - vals[1]);
    if (op == "div") {
        if (vals[1] == 0.0) throw MathError(MathErrorCode::DivisionByZero, op, "division by zero");
        return fin(op, vals[0] / vals[1]);
    }
    if (op == "pow") return pow_checked(vals[0], vals[1]);
    if (op == "hypot") return fin(op, std::hypot(vals[0], vals[1]));
    if (op == "logsumexp") return fin(op, logsumexp(vals));
    return unary(op, vals[0]);
}

}  // namespace biofax_math
