// Standalone Biofax verified multi-function simulator (biofax.sim_archive.v1), C++20 target.
// Zero external dependencies: self-contained JSON reader/writer and a dense two-phase simplex (<= 128 reactions).
// Build: g++ -std=c++20 -O2 -fno-fast-math -ffp-contract=off simulator.cpp -o biofax_sim_standalone
// JSON request on stdin -> JSON response on stdout. The sealed model is compiled in from model_data.hpp.

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <iostream>
#include <iterator>
#include <limits>
#include <map>
#include <memory>
#include <optional>
#include <sstream>
#include <string>
#include <utility>
#include <vector>

#include "biofax_math.hpp"
#include "model_data.hpp"

static const double INF = std::numeric_limits<double>::infinity();
static const double BIG_M = 1000.0;
static const double ACTIVE_EPS = 1e-9;
static const double MDF_FLUX_EPS = 1e-6;
static const double R_GAS = 8.314462618e-3;
static const double MDF_SHADOW_EPS = 1e-3;
static const char* IN_DOMAIN = "IN_CERTIFIED_DOMAIN";
static const char* OUT_DOMAIN = "OUT_OF_CERTIFIED_DOMAIN";

// ------------------------------------------------------------------------------------------------ JSON
struct J {
    enum T { Null, Bool, Num, Str, Arr, Obj } t = Null;
    bool b = false;
    double n = 0.0;
    bool is_int = false;  // numeric literal without fraction / exponent (strict integer arguments)
    std::string s;
    std::vector<J> a;
    std::vector<std::pair<std::string, J>> o;

    J() {}
    J(std::nullptr_t) {}
    J(bool v) : t(Bool), b(v) {}
    J(int v) : t(Num), n(v) {}
    J(size_t v) : t(Num), n((double)v) {}
    J(double v) : t(std::isfinite(v) ? Num : Null), n(v) {}
    J(const char* v) : t(Str), s(v) {}
    J(const std::string& v) : t(Str), s(v) {}
    static J array() { J j; j.t = Arr; return j; }
    static J object() { J j; j.t = Obj; return j; }
    J& push(J v) { a.push_back(std::move(v)); return *this; }
    J& set(const std::string& k, J v) {
        for (auto& kv : o) if (kv.first == k) { kv.second = std::move(v); return *this; }
        o.emplace_back(k, std::move(v));
        return *this;
    }
    const J* get(const std::string& k) const {
        for (auto& kv : o) if (kv.first == k) return &kv.second;
        return nullptr;
    }
    const J& at(const std::string& k) const {
        const J* p = get(k);
        static const J nul;
        return p ? *p : nul;
    }
    bool is_null() const { return t == Null; }
};

struct Parser {
    const std::string& src;
    size_t i = 0;
    int depth = 0;  // container nesting guard: a pathologically deep document is a typed parse error, never a stack overflow
    explicit Parser(const std::string& s) : src(s) {}
    void ws() { while (i < src.size() && (src[i] == ' ' || src[i] == '\n' || src[i] == '\t' || src[i] == '\r')) ++i; }
    [[noreturn]] void fail(const char* m) { throw std::runtime_error(std::string("JSON parse error: ") + m); }
    J parse() { J v = value(); ws(); if (i != src.size()) fail("trailing data"); return v; }
    J value() {
        ws();
        if (i >= src.size()) fail("unexpected end");
        char c = src[i];
        if (c == '{' || c == '[') {
            if (++depth > 256) fail("document nested too deeply");
            J v = (c == '{') ? object() : array();
            --depth;
            return v;
        }
        if (c == '"') return J(string());
        if (src.compare(i, 4, "true") == 0) { i += 4; return J(true); }
        if (src.compare(i, 5, "false") == 0) { i += 5; return J(false); }
        if (src.compare(i, 4, "null") == 0) { i += 4; return J(nullptr); }
        // non-finite literals are kept as non-finite numbers so the argument layer rejects them with BAD_ARGUMENT
        if (src.compare(i, 3, "NaN") == 0) { i += 3; J v; v.t = J::Num; v.n = std::numeric_limits<double>::quiet_NaN(); return v; }
        if (src.compare(i, 8, "Infinity") == 0) { i += 8; J v; v.t = J::Num; v.n = INF; return v; }
        if (src.compare(i, 9, "-Infinity") == 0) { i += 9; J v; v.t = J::Num; v.n = -INF; return v; }
        return number();
    }
    J number() {
        size_t st = i;
        if (i < src.size() && (src[i] == '-' || src[i] == '+')) ++i;
        while (i < src.size() && (isdigit((unsigned char)src[i]) || src[i] == '.' || src[i] == 'e' || src[i] == 'E' || src[i] == '-' || src[i] == '+')) ++i;
        if (st == i) fail("bad number");
        std::string tok = src.substr(st, i - st);
        J v;
        v.t = J::Num;
        v.n = std::strtod(tok.c_str(), nullptr);  // overflowing literals become +-inf and are rejected by the argument layer
        v.is_int = tok.find_first_of(".eE") == std::string::npos && tok.size() > 0 && tok != "-" && tok != "+";
        return v;
    }
    std::string string() {
        std::string out;
        ++i;
        while (i < src.size() && src[i] != '"') {
            char c = src[i++];
            if (c == '\\') {
                char e = src[i++];
                switch (e) {
                    case 'n': out += '\n'; break;
                    case 't': out += '\t'; break;
                    case 'r': out += '\r'; break;
                    case 'b': out += '\b'; break;
                    case 'f': out += '\f'; break;
                    case 'u': {
                        unsigned cp = (unsigned)std::stoul(src.substr(i, 4), nullptr, 16);
                        i += 4;
                        if (cp < 0x80) out += (char)cp;
                        else if (cp < 0x800) { out += (char)(0xC0 | (cp >> 6)); out += (char)(0x80 | (cp & 0x3F)); }
                        else { out += (char)(0xE0 | (cp >> 12)); out += (char)(0x80 | ((cp >> 6) & 0x3F)); out += (char)(0x80 | (cp & 0x3F)); }
                        break;
                    }
                    default: out += e;
                }
            } else out += c;
        }
        if (i >= src.size()) fail("unterminated string");
        ++i;
        return out;
    }
    J array() {
        J v = J::array();
        ++i; ws();
        if (src[i] == ']') { ++i; return v; }
        while (true) {
            v.push(value()); ws();
            if (src[i] == ',') { ++i; continue; }
            if (src[i] == ']') { ++i; break; }
            fail("bad array");
        }
        return v;
    }
    J object() {
        J v = J::object();
        ++i; ws();
        if (src[i] == '}') { ++i; return v; }
        while (true) {
            ws();
            std::string k = string(); ws();
            if (src[i] != ':') fail("expected ':'");
            ++i;
            v.set(k, value()); ws();
            if (src[i] == ',') { ++i; continue; }
            if (src[i] == '}') { ++i; break; }
            fail("bad object");
        }
        return v;
    }
};

static void esc(const std::string& s, std::string& out) {
    out += '"';
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\t': out += "\\t"; break;
            case '\r': out += "\\r"; break;
            default:
                if (c < 0x20) { char buf[8]; std::snprintf(buf, sizeof buf, "\\u%04x", c); out += buf; }
                else out += (char)c;
        }
    }
    out += '"';
}

static void dump(const J& j, std::string& out) {
    switch (j.t) {
        case J::Null: out += "null"; break;
        case J::Bool: out += j.b ? "true" : "false"; break;
        case J::Num: { char buf[40]; std::snprintf(buf, sizeof buf, "%.17g", j.n); out += buf; break; }
        case J::Str: esc(j.s, out); break;
        case J::Arr: {
            out += '[';
            for (size_t k = 0; k < j.a.size(); ++k) { if (k) out += ','; dump(j.a[k], out); }
            out += ']';
            break;
        }
        case J::Obj: {
            out += '{';
            for (size_t k = 0; k < j.o.size(); ++k) { if (k) out += ','; esc(j.o[k].first, out); out += ':'; dump(j.o[k].second, out); }
            out += '}';
            break;
        }
    }
}

// ----------------------------------------------------------------------------------------------- errors
struct SimErr {
    std::string code, msg;
};

static std::string g(double x) {
    char buf[40];
    std::snprintf(buf, sizeof buf, "%g", x);
    return buf;
}

// ------------------------------------------------------------------------------------------ simplex LP
struct Row {
    std::vector<double> a;
    double b;
    bool le;
};

struct LpRes {
    std::string status;
    double obj = std::nan("");
    std::vector<double> x;
};

// min/max c.x subject to rows (EQ or LE) and lb <= x <= ub, via a dense two-phase simplex with Bland's rule.
static LpRes simplex(const std::vector<double>& c, const std::vector<double>& lb, const std::vector<double>& ub, const std::vector<Row>& rows_in, bool maximize) {
    const size_t n = c.size();
    std::vector<int> kind(n);        // 0: x = lb + y, 1: x = ub - y, 2: x = y1 - y2
    std::vector<int> c1(n), c2(n, -1);
    std::vector<double> shift(n, 0.0);
    size_t ncol = 0;
    std::vector<Row> rows = rows_in;
    for (size_t j = 0; j < n; ++j) {
        if (std::isfinite(lb[j])) { kind[j] = 0; shift[j] = lb[j]; c1[j] = (int)ncol++; }
        else if (std::isfinite(ub[j])) { kind[j] = 1; shift[j] = ub[j]; c1[j] = (int)ncol++; }
        else { kind[j] = 2; c1[j] = (int)ncol++; c2[j] = (int)ncol++; }
    }
    // upper-bound rows for kind 0 with finite ub
    std::vector<std::pair<size_t, double>> ubrows;
    for (size_t j = 0; j < n; ++j) if (kind[j] == 0 && std::isfinite(ub[j])) {
        if (ub[j] < lb[j] - 1e-12) return {"INFEASIBLE", std::nan(""), {}};
        ubrows.emplace_back(j, ub[j] - lb[j]);
    }
    const size_t R = rows.size() + ubrows.size();
    size_t n_le = ubrows.size();
    for (auto& r : rows) if (r.le) ++n_le;
    const size_t nstruct = ncol;
    const size_t nslack = n_le;
    const size_t total = nstruct + nslack + R;          // structural + slack + artificial
    const size_t W = total + 1;                          // + RHS
    std::vector<std::vector<double>> T(R + 1, std::vector<double>(W, 0.0));
    size_t slack_at = nstruct;
    size_t ri = 0;
    auto place = [&](const std::vector<double>& arow, double b, bool le) {
        double rhs = b;
        for (size_t j = 0; j < n; ++j) {
            double a = arow[j];
            if (a == 0.0) continue;
            if (kind[j] == 0) { T[ri][c1[j]] += a; rhs -= a * shift[j]; }
            else if (kind[j] == 1) { T[ri][c1[j]] -= a; rhs -= a * shift[j]; }
            else { T[ri][c1[j]] += a; T[ri][c2[j]] -= a; }
        }
        if (le) T[ri][slack_at++] = 1.0;
        T[ri][W - 1] = rhs;
        ++ri;
    };
    for (auto& r : rows) place(r.a, r.b, r.le);
    for (auto& ur : ubrows) {  // y_j <= ub_j - lb_j, written directly in the shifted variable
        T[ri][c1[ur.first]] = 1.0;
        T[ri][slack_at++] = 1.0;
        T[ri][W - 1] = ur.second;
        ++ri;
    }
    std::vector<size_t> basis(R);
    for (size_t i = 0; i < R; ++i) {
        if (T[i][W - 1] < 0) for (size_t k = 0; k < W; ++k) T[i][k] = -T[i][k];
        T[i][nstruct + nslack + i] = 1.0;
        basis[i] = nstruct + nslack + i;
    }
    const double EPS = 1e-9;
    auto pivot = [&](size_t pr, size_t pc) {
        double pv = T[pr][pc];
        for (size_t k = 0; k < W; ++k) T[pr][k] /= pv;
        for (size_t i = 0; i <= R; ++i) {
            if (i == pr) continue;
            double f = T[i][pc];
            if (f == 0.0) continue;
            for (size_t k = 0; k < W; ++k) T[i][k] -= f * T[pr][k];
        }
        basis[pr] = pc;
    };
    // Returns 0 optimal, 1 unbounded, 2 iteration limit. `banned_from` excludes artificial columns in phase II.
    auto run = [&](size_t ncols_allowed) -> int {
        for (long it = 0; it < 200000; ++it) {
            size_t pc = W;
            for (size_t j = 0; j < ncols_allowed; ++j) if (T[R][j] < -EPS) { pc = j; break; }
            if (pc == W) return 0;
            size_t pr = R;
            double best = INF;
            for (size_t i = 0; i < R; ++i) {
                if (T[i][pc] > EPS) {
                    double ratio = T[i][W - 1] / T[i][pc];
                    if (ratio < best - 1e-12 || (std::fabs(ratio - best) <= 1e-12 && pr != R && basis[i] < basis[pr])) { best = ratio; pr = i; }
                }
            }
            if (pr == R) return 1;
            pivot(pr, pc);
        }
        return 2;
    };
    // Phase I: minimise the sum of artificials.
    for (size_t k = 0; k < W; ++k) T[R][k] = 0.0;
    for (size_t i = 0; i < R; ++i) T[R][nstruct + nslack + i] = 1.0;
    for (size_t i = 0; i < R; ++i) for (size_t k = 0; k < W; ++k) T[R][k] -= T[i][k];
    int st = run(total);
    if (st == 2) return {"INCONCLUSIVE", std::nan(""), {}};
    if (-T[R][W - 1] > 1e-7) return {"INFEASIBLE", std::nan(""), {}};
    for (size_t i = 0; i < R; ++i) {
        if (basis[i] >= nstruct + nslack) {
            for (size_t j = 0; j < nstruct + nslack; ++j) if (std::fabs(T[i][j]) > 1e-8) { pivot(i, j); break; }
        }
    }
    // Phase II.
    std::vector<double> cc(nstruct + nslack, 0.0);
    for (size_t j = 0; j < n; ++j) {
        double cj = maximize ? -c[j] : c[j];
        if (kind[j] == 0) cc[c1[j]] += cj;
        else if (kind[j] == 1) cc[c1[j]] -= cj;
        else { cc[c1[j]] += cj; cc[c2[j]] -= cj; }
    }
    for (size_t k = 0; k < W; ++k) T[R][k] = 0.0;
    for (size_t j = 0; j < nstruct + nslack; ++j) T[R][j] = cc[j];
    for (size_t i = 0; i < R; ++i) {
        double cb = basis[i] < nstruct + nslack ? cc[basis[i]] : 0.0;
        if (cb != 0.0) for (size_t k = 0; k < W; ++k) T[R][k] -= cb * T[i][k];
    }
    st = run(nstruct + nslack);
    if (st == 1) return {"INCONCLUSIVE", std::nan(""), {}};
    if (st == 2) return {"INCONCLUSIVE", std::nan(""), {}};
    std::vector<double> y(nstruct + nslack, 0.0);
    for (size_t i = 0; i < R; ++i) if (basis[i] < nstruct + nslack) y[basis[i]] = T[i][W - 1];
    LpRes res;
    res.status = "OPTIMAL";
    res.x.assign(n, 0.0);
    double obj = 0.0;
    for (size_t j = 0; j < n; ++j) {
        double x;
        if (kind[j] == 0) x = shift[j] + y[c1[j]];
        else if (kind[j] == 1) x = shift[j] - y[c1[j]];
        else x = y[c1[j]] - y[c2[j]];
        res.x[j] = x;
        obj += c[j] * x;
    }
    res.obj = obj;
    return res;
}

// ------------------------------------------------------------------------------------------------ model
struct Model {
    std::vector<std::string> species, rxns;
    std::vector<bool> is_ex;
    std::vector<double> lb, ub, refflux, ngam_dummy;
    std::vector<Row> rows;                       // species balances (EQ, rhs 0)
    std::vector<std::vector<std::pair<size_t, double>>> col_terms;
    size_t feed = 0, prod = 0, atpm = 0;
    double ngam = 0, gam = 0, uptake_max = 0, mu_floor = 0, temp_k = 310.15;
    std::string seal, chassis, init_lock_seal, feedstock, product;
    std::vector<std::optional<double>> dg0;
    std::vector<std::pair<double, double>> conc;
    struct Pin { std::string a, b; double lo, hi; };
    std::vector<Pin> pins;
    std::vector<std::string> act_one, archetypes;
    std::optional<double> ode_vol;
    size_t n() const { return rxns.size(); }
    bool has(const std::string& a) const { return std::find(archetypes.begin(), archetypes.end(), a) != archetypes.end(); }
};

static std::optional<double> optnum(const J& j) { if (j.t == J::Num) return j.n; return std::nullopt; }

static Model load_model() {
    std::string spec_text(BIOFAX_MODEL_SPEC_JSON);
    Parser p(spec_text);
    J s = p.parse();
    Model m;
    for (auto& x : s.at("species").a) m.species.push_back(x.s);
    for (auto& x : s.at("rxn_ids").a) m.rxns.push_back(x.s);
    for (auto& x : s.at("is_exchange").a) m.is_ex.push_back(x.b);
    const size_t n = m.rxns.size();
    std::vector<std::vector<std::pair<size_t, double>>> rows_t(m.species.size());
    m.col_terms.assign(n, {});
    for (auto& t : s.at("S").a) {
        size_t i = (size_t)t.a[0].n, j = (size_t)t.a[1].n;
        double a = t.a[2].n / t.a[3].n;
        rows_t[i].emplace_back(j, a);
        m.col_terms[j].emplace_back(i, a);
    }
    for (auto& r : rows_t) if (!r.empty()) {
        Row row{std::vector<double>(n, 0.0), 0.0, false};
        for (auto& kv : r) row.a[kv.first] += kv.second;
        m.rows.push_back(std::move(row));
    }
    for (auto& x : s.at("lb").a) m.lb.push_back(x.t == J::Num ? x.n : -INF);
    for (auto& x : s.at("ub").a) m.ub.push_back(x.t == J::Num ? x.n : INF);
    auto find = [&](const std::string& name) { return (size_t)(std::find(m.rxns.begin(), m.rxns.end(), name) - m.rxns.begin()); };
    m.feed = find(s.at("feed_ex").s);
    m.prod = find(s.at("prod_ex").s);
    m.atpm = find(s.at("atpm_id").s);
    m.ngam = s.at("ngam").n;
    m.gam = s.at("gam").n;
    const J& lock = s.at("lock");
    m.uptake_max = lock.at("uptake_max").n;
    m.mu_floor = lock.at("mu_min").n;
    m.feedstock = lock.at("feedstock").s;
    m.product = lock.at("product").s;
    m.seal = s.at("bioir_seal").s;
    m.chassis = s.at("chassis_profile").s;
    m.init_lock_seal = s.at("init_lock_seal").s;
    const J& md = s.at("mdf");
    for (auto& x : md.at("dg0").a) m.dg0.push_back(optnum(x));
    for (auto& x : md.at("conc_bounds_M").a) m.conc.emplace_back(x.a[0].n, x.a[1].n);
    for (auto& x : md.at("ratio_pins").a) m.pins.push_back({x.a[0].s, x.a[1].s, x.a[2].n, x.a[3].n});
    if (md.at("temp_k").t == J::Num) m.temp_k = md.at("temp_k").n;
    for (auto& x : md.at("activity_one").a) m.act_one.push_back(x.s);
    for (auto& x : s.at("archetypes").a) m.archetypes.push_back(x.s);
    m.refflux.assign(n, 0.0);
    for (auto& kv : s.at("reference_flux").o) {
        size_t j = find(kv.first);
        if (j < n) m.refflux[j] = kv.second.n;
    }
    if (s.at("ode").t == J::Obj) m.ode_vol = s.at("ode").at("cell_volume_l_gdw").n;
    return m;
}

static bool contains(const std::vector<std::string>& v, const std::string& x) { return std::find(v.begin(), v.end(), x) != v.end(); }

struct Sol {
    std::string status;
    double obj;
    std::vector<double> flux;
};

static Sol solve_flux(const Model& m, const std::vector<double>& c, const std::vector<double>& lb, const std::vector<double>& ub, bool maximize) {
    LpRes r = simplex(c, lb, ub, m.rows, maximize);
    if (r.status != "OPTIMAL") return {r.status, std::nan(""), {}};
    for (auto& v : r.x) if (std::fabs(v) < ACTIVE_EPS) v = 0.0;
    return {"OPTIMAL", r.obj, r.x};
}

struct Ov { size_t j; double lo, hi; };
typedef std::vector<Ov> Overrides;

static void operating_bounds(const Model& m, double uptake, double mu, const Overrides& ov, std::vector<double>& lb, std::vector<double>& ub) {
    lb = m.lb; ub = m.ub;
    lb[m.feed] = -uptake; ub[m.feed] = 0.0;
    lb[m.atpm] = m.ngam + m.gam * mu; ub[m.atpm] = BIG_M;
    for (auto& o : ov) { lb[o.j] = o.lo; ub[o.j] = o.hi; }
}

static double residual(const Model& m, const std::vector<double>& lb, const std::vector<double>& ub, const std::vector<double>& v) {
    double worst = 0.0;
    for (auto& r : m.rows) {
        double s = 0.0;
        for (size_t j = 0; j < v.size(); ++j) s += r.a[j] * v[j];
        worst = std::max(worst, std::fabs(s));
    }
    for (size_t j = 0; j < v.size(); ++j) {
        if (std::isfinite(lb[j])) worst = std::max(worst, lb[j] - v[j]);
        if (std::isfinite(ub[j])) worst = std::max(worst, v[j] - ub[j]);
    }
    return std::max(worst, 0.0);
}

// ------------------------------------------------------------------------------------------------ MDF
struct MdfSetup {
    bool ok = false;
    std::string reason;
    std::vector<size_t> active;
    std::vector<std::vector<double>> rows;
    std::vector<double> dg0;
    std::vector<std::pair<double, double>> ln_b;
    struct P { size_t num, den; double lo, hi; };
    std::vector<P> pins;
};

static MdfSetup mdf_setup(const Model& m, const std::vector<double>& flux) {
    MdfSetup st;
    for (size_t j = 0; j < m.n(); ++j) if (!m.is_ex[j] && std::fabs(flux[j]) > MDF_FLUX_EPS) st.active.push_back(j);
    if (st.active.empty()) { st.reason = "no active internal reactions"; return st; }
    for (size_t j : st.active) if (!m.dg0[j]) { st.reason = "missing dG0' for active reactions"; return st; }
    std::vector<size_t> mets;
    for (size_t j : st.active) for (auto& kv : m.col_terms[j]) {
        if (!contains(m.act_one, m.species[kv.first]) && std::find(mets.begin(), mets.end(), kv.first) == mets.end()) mets.push_back(kv.first);
    }
    std::sort(mets.begin(), mets.end(), [&](size_t a, size_t b) { return m.species[a] < m.species[b]; });
    for (size_t j : st.active) {
        double sign = flux[j] > 0 ? 1.0 : -1.0;
        std::vector<double> row(mets.size(), 0.0);
        for (auto& kv : m.col_terms[j]) {
            auto it = std::find(mets.begin(), mets.end(), kv.first);
            if (it != mets.end()) row[it - mets.begin()] = sign * kv.second;
        }
        st.rows.push_back(row);
        st.dg0.push_back(sign * *m.dg0[j]);
    }
    for (size_t i : mets) st.ln_b.emplace_back(std::log(m.conc[i].first), std::log(m.conc[i].second));
    for (auto& p : m.pins) {
        int pa = -1, pb = -1;
        for (size_t q = 0; q < mets.size(); ++q) {
            if (m.species[mets[q]] == p.a) pa = (int)q;
            if (m.species[mets[q]] == p.b) pb = (int)q;
        }
        if (pa >= 0 && pb >= 0) st.pins.push_back({(size_t)pa, (size_t)pb, std::log(p.lo), std::log(p.hi)});
    }
    st.ok = true;
    return st;
}

static std::optional<double> mdf_solve(const MdfSetup& st, const std::vector<double>& dg0, double temp_k) {
    double rt = R_GAS * temp_k;
    size_t nm = st.ln_b.size();
    std::vector<Row> rows;
    for (size_t i = 0; i < dg0.size(); ++i) {
        Row r{std::vector<double>(nm + 1, 0.0), -dg0[i], true};
        r.a[0] = 1.0;
        for (size_t q = 0; q < nm; ++q) r.a[1 + q] = rt * st.rows[i][q];
        rows.push_back(std::move(r));
    }
    for (auto& p : st.pins) {
        Row r1{std::vector<double>(nm + 1, 0.0), p.hi, true};
        r1.a[1 + p.num] = 1.0; r1.a[1 + p.den] = -1.0;
        rows.push_back(std::move(r1));
        Row r2{std::vector<double>(nm + 1, 0.0), -p.lo, true};
        r2.a[1 + p.num] = -1.0; r2.a[1 + p.den] = 1.0;
        rows.push_back(std::move(r2));
    }
    std::vector<double> c(nm + 1, 0.0), cl{-INF}, cu{INF};
    c[0] = 1.0;
    for (auto& b : st.ln_b) { cl.push_back(b.first); cu.push_back(b.second); }
    LpRes r = simplex(c, cl, cu, rows, true);
    if (r.status != "OPTIMAL") return std::nullopt;
    return r.x[0];
}

static J mdf_analysis(const Model& m, const std::vector<double>& flux, bool shadow) {
    MdfSetup st = mdf_setup(m, flux);
    J out = J::object();
    if (!st.ok) { out.set("status", "UNAVAILABLE").set("mdf_kj_mol", nullptr).set("reason", st.reason); return out; }
    auto base = mdf_solve(st, st.dg0, m.temp_k);
    if (!base) { out.set("status", "INFEASIBLE").set("mdf_kj_mol", nullptr).set("reason", "MDF LP not optimal"); return out; }
    out.set("status", "OPTIMAL").set("mdf_kj_mol", *base).set("n_active_reactions", st.active.size());
    if (shadow) {
        J sh = J::object();
        for (size_t k = 0; k < st.active.size(); ++k) {
            std::vector<double> bumped = st.dg0;
            bumped[k] += MDF_SHADOW_EPS;
            auto v = mdf_solve(st, bumped, m.temp_k);
            sh.set(m.rxns[st.active[k]], v ? std::fabs((*v - *base) / MDF_SHADOW_EPS) : 0.0);
        }
        out.set("shadow_prices", sh);
    }
    return out;
}

// ---------------------------------------------------------------------------------------------- domain
struct Dom {
    bool ok = true;
    std::vector<std::string> violations;
};

static Dom check_domain(const Model& m, double uptake, double mu, const Overrides& ov) {
    Dom d;
    if (uptake > m.uptake_max + 1e-9) d.violations.push_back("glucose_uptake=" + g(uptake) + " > " + g(m.uptake_max) + " mmol/gDW/h (INIT_LOCK uptake ceiling)");
    if (uptake < 0) d.violations.push_back("glucose_uptake=" + g(uptake) + " < 0 mmol/gDW/h");
    if (mu < m.mu_floor - 1e-12) d.violations.push_back("mu_min=" + g(mu) + " < " + g(m.mu_floor) + " 1/h (INIT_LOCK growth floor)");
    for (auto& o : ov) if (o.lo < m.lb[o.j] - 1e-12 || o.hi > m.ub[o.j] + 1e-12)
        d.violations.push_back("bound override " + m.rxns[o.j] + "=[" + g(o.lo) + ", " + g(o.hi) + "] widens sealed bounds [" + g(m.lb[o.j]) + ", " + g(m.ub[o.j]) + "]");
    d.ok = d.violations.empty();
    return d;
}

static Dom merge_domain(const std::vector<Dom>& checks, const std::string& what) {
    Dom out;
    size_t bad = 0;
    for (auto& c : checks) if (!c.ok) ++bad;
    if (!bad) return out;
    for (auto& c : checks) if (!c.ok) for (auto& s : c.violations) {
        std::string key = s.substr(0, s.find('='));
        bool seen = false;
        for (auto& u : out.violations) if (u.rfind(key, 0) == 0) seen = true;
        if (!seen) out.violations.push_back(s);
    }
    out.violations.push_back(std::to_string(bad) + " of " + std::to_string(checks.size()) + " " + what + " lie outside the certified domain");
    out.ok = false;
    return out;
}

static const char* dom_tag(const Dom& d) { return d.ok ? IN_DOMAIN : OUT_DOMAIN; }

static J dom_json(const Dom& d) {
    J v = J::array();
    for (auto& s : d.violations) v.push(s);
    J o = J::object();
    o.set("in_certified_domain", d.ok).set("status_tag", dom_tag(d)).set("violations", v);
    return o;
}

// ---------------------------------------------------------------------------------------------- arguments
// Strict argument contract (identical in the python / rust / cpp20 targets; see parity_compare.NEGATIVE_VECTORS):
// finite JSON numbers only (never bool / null / string), integer literals for step counts, no silent coercion to a default.
static double finite_number(const J& x, const std::string& what) {
    if (x.t != J::Num || !std::isfinite(x.n)) throw SimErr{"BAD_ARGUMENT", what + " must be a finite JSON number"};
    return x.n;
}

static double num(const J& args, const std::string& key, double def, double lo, double hi) {
    const J* p = args.get(key);
    double v = p ? finite_number(*p, "'" + key + "'") : def;
    if (!(lo <= v && v <= hi)) throw SimErr{"BAD_ARGUMENT", "'" + key + "' must be within [" + g(lo) + ", " + g(hi) + "]"};
    return v;
}

static size_t int_arg(const J& args, const std::string& key, long long def, long long lo, long long hi) {
    const J* p = args.get(key);
    long long v = def;
    if (p) {
        if (p->t != J::Num || !p->is_int || !std::isfinite(p->n)) throw SimErr{"BAD_ARGUMENT", "'" + key + "' must be an integer"};
        if (std::fabs(p->n) > 9e15) throw SimErr{"BAD_ARGUMENT", "'" + key + "' must be within [" + std::to_string(lo) + ", " + std::to_string(hi) + "]"};
        v = (long long)p->n;
    }
    if (v < lo || v > hi) throw SimErr{"BAD_ARGUMENT", "'" + key + "' must be within [" + std::to_string(lo) + ", " + std::to_string(hi) + "]"};
    return (size_t)v;
}

static bool flag_arg(const J& args, const std::string& key) {
    const J* p = args.get(key);
    if (!p) return false;
    if (p->t != J::Bool) throw SimErr{"BAD_ARGUMENT", "'" + key + "' must be a JSON boolean"};
    return p->b;
}

static Overrides overrides_of(const Model& m, const J& args) {
    Overrides ov;
    const J* o = args.get("bound_overrides");
    if (!o) return ov;
    if (o->t != J::Obj) throw SimErr{"BAD_ARGUMENT", "bound_overrides must be an object {reaction_id: [lo, hi]}"};
    for (auto& kv : o->o) {
        auto it = std::find(m.rxns.begin(), m.rxns.end(), kv.first);
        if (it == m.rxns.end()) throw SimErr{"BAD_ARGUMENT", "unknown reaction '" + kv.first + "' in bound_overrides"};
        if (kv.second.t != J::Arr || kv.second.a.size() != 2) throw SimErr{"BAD_ARGUMENT", "bound_overrides[" + kv.first + "] must be exactly [lo, hi]"};
        double lo = finite_number(kv.second.a[0], "bound_overrides[" + kv.first + "][0]"), hi = finite_number(kv.second.a[1], "bound_overrides[" + kv.first + "][1]");
        if (lo > hi) throw SimErr{"BAD_ARGUMENT", "bound_overrides[" + kv.first + "] needs lo <= hi"};
        ov.push_back({(size_t)(it - m.rxns.begin()), lo, hi});
    }
    return ov;
}

struct Pt {
    double u, mu;
    Overrides ov;
};

static Pt point(const Model& m, const J& args) {
    for (auto& kv : args.o) if (kv.first != "glucose_uptake" && kv.first != "mu_min" && kv.first != "bound_overrides" && kv.first != "include_flux")
        throw SimErr{"BAD_ARGUMENT", "unknown probe argument(s): " + kv.first};
    return {num(args, "glucose_uptake", m.uptake_max, 0.0, 1000.0), num(args, "mu_min", m.mu_floor, 0.0, 10.0), overrides_of(m, args)};
}

// ------------------------------------------------------------------------------------------- functions
struct Probe {
    J json;
    Dom dom;
    std::string status;
    double v = std::nan("");
};

static Probe probe_core(const Model& m, double uptake, double mu, const Overrides& ov, bool full, bool flux_out) {
    std::vector<double> lb, ub;
    operating_bounds(m, uptake, mu, ov, lb, ub);
    std::vector<double> c(m.n(), 0.0);
    c[m.prod] = 1.0;
    Sol sol = solve_flux(m, c, lb, ub, true);
    Probe p;
    p.dom = check_domain(m, uptake, mu, ov);
    p.status = sol.status;
    if (sol.status == "OPTIMAL") p.v = sol.obj;
    J viol = J::array();
    for (auto& s : p.dom.violations) viol.push(s);
    J o = J::object();
    o.set("glucose_uptake", uptake).set("mu_min", mu).set("fba_status", sol.status);
    o.set("v_prod_max", sol.status == "OPTIMAL" ? J(sol.obj) : J(nullptr));
    o.set("domain_status", dom_tag(p.dom)).set("violations", viol);
    if (sol.status == "OPTIMAL" && full) {
        o.set("residual", residual(m, lb, ub, sol.flux));
        J mdf = mdf_analysis(m, sol.flux, false);
        o.set("mdf_status", mdf.at("status")).set("mdf_kj_mol", mdf.at("mdf_kj_mol"));
        size_t act = 0;
        for (size_t j = 0; j < m.n(); ++j) if (!m.is_ex[j] && std::fabs(sol.flux[j]) > ACTIVE_EPS) ++act;
        o.set("active_reactions", act);
        if (flux_out) {
            J f = J::object();
            for (size_t j = 0; j < m.n(); ++j) if (sol.flux[j] != 0.0) f.set(m.rxns[j], sol.flux[j]);
            o.set("flux", f);
        }
    }
    p.json = o;
    return p;
}

struct FnOut {
    J result;
    Dom dom;
};

static FnOut fn_probe(const Model& m, const J& args) {
    Pt p = point(m, args);
    bool want = flag_arg(args, "include_flux");
    Probe r = probe_core(m, p.u, p.mu, p.ov, true, want);
    return {r.json, r.dom};
}

static std::string axis_of(const J& args, const std::string& key, const std::string& def) {
    const J* p = args.get(key);
    if (p && p->t != J::Str) throw SimErr{"BAD_ARGUMENT", "axis must be one of glucose_uptake, mu_min"};
    std::string a = p ? p->s : def;
    if (a != "glucose_uptake" && a != "mu_min") throw SimErr{"BAD_ARGUMENT", "axis must be one of glucose_uptake, mu_min"};
    return a;
}

static double axis_default_hi(const Model& m, const std::string& axis) { return axis == "glucose_uptake" ? 1.4 * m.uptake_max : std::max(0.5, 2.0 * m.mu_floor); }

static std::vector<double> axis_values(const J& args, const std::string& prefix, double hi, double max_steps, double def_steps) {
    double start = num(args, prefix + "start", 0.0, 0.0, 1000.0);
    double stop = num(args, prefix + "stop", hi, 0.0, 1000.0);
    size_t steps = int_arg(args, prefix + "steps", (long long)def_steps, 2, (long long)max_steps);
    std::vector<double> xs;
    for (size_t k = 0; k < steps; ++k) xs.push_back(start + (stop - start) * (double)k / (double)(steps - 1));
    return xs;
}

static double boundary(const Model& m, const std::string& axis) { return axis == "glucose_uptake" ? m.uptake_max : m.mu_floor; }
static const char* kind_of(const std::string& axis) { return axis == "glucose_uptake" ? "upper" : "lower"; }

static J lite(const Probe& p, const char* xkey, double x) {
    J o = J::object();
    o.set(xkey, x).set("fba_status", p.status).set("v_prod_max", std::isfinite(p.v) ? J(p.v) : J(nullptr)).set("domain_status", dom_tag(p.dom));
    return o;
}

static FnOut fn_sweep_1d(const Model& m, const J& args) {
    std::string axis = axis_of(args, "axis", "glucose_uptake");
    std::vector<double> xs = axis_values(args, "", axis_default_hi(m, axis), 201.0, 25.0);
    double u0 = num(args, "glucose_uptake", m.uptake_max, 0.0, 1000.0), mu0 = num(args, "mu_min", m.mu_floor, 0.0, 10.0);
    J pts = J::array();
    std::vector<Dom> checks;
    for (double x : xs) {
        double u = axis == "glucose_uptake" ? x : u0, mu = axis == "glucose_uptake" ? mu0 : x;
        Probe p = probe_core(m, u, mu, {}, false, false);
        pts.push(lite(p, "x", x));
        checks.push_back(p.dom);
    }
    J o = J::object();
    o.set("axis", axis).set("points", pts).set("certified_boundary", boundary(m, axis)).set("boundary_kind", kind_of(axis));
    return {o, merge_domain(checks, "sweep points")};
}

static FnOut fn_sweep_2d(const Model& m, const J& args) {
    std::string xa = axis_of(args, "x_axis", "glucose_uptake"), ya = axis_of(args, "y_axis", "mu_min");
    if (xa == ya) throw SimErr{"BAD_ARGUMENT", "x_axis and y_axis must differ"};
    std::vector<double> xs = axis_values(args, "x_", axis_default_hi(m, xa), 41.0, 5.0);
    std::vector<double> ys = axis_values(args, "y_", axis_default_hi(m, ya), 41.0, 5.0);
    J cells = J::array(), jx = J::array(), jy = J::array();
    for (double x : xs) jx.push(x);
    for (double y : ys) jy.push(y);
    std::vector<Dom> checks;
    for (double y : ys) for (double x : xs) {
        double u = xa == "glucose_uptake" ? x : y, mu = xa == "glucose_uptake" ? y : x;
        Probe p = probe_core(m, u, mu, {}, false, false);
        J c = lite(p, "x", x);
        c.set("y", y);
        cells.push(c);
        checks.push_back(p.dom);
    }
    J o = J::object();
    o.set("x_axis", xa).set("y_axis", ya).set("xs", jx).set("ys", jy).set("cells", cells).set("x_boundary", boundary(m, xa)).set("y_boundary", boundary(m, ya))
     .set("x_boundary_kind", kind_of(xa)).set("y_boundary_kind", kind_of(ya));
    return {o, merge_domain(checks, "grid cells")};
}

static FnOut fn_sensitivity(const Model& m, const J& args) {
    Pt p = point(m, args);
    Probe base = probe_core(m, p.u, p.mu, p.ov, false, false);
    J out = J::object();
    out.set("glucose_uptake", p.u).set("mu_min", p.mu).set("fba_status", base.status).set("v_prod_max", base.json.at("v_prod_max"))
       .set("dv_du", nullptr).set("dv_dmu", nullptr).set("binding_constraints", J::array()).set("mdf_shadow_prices", J::object())
       .set("method", "one-sided finite difference");
    if (base.status != "OPTIMAL") return {out, base.dom};
    auto fd = [&](bool axis_u) -> J {
        double h = 1e-3 * std::max(1.0, std::fabs(axis_u ? p.u : p.mu));
        for (double sgn : {1.0, -1.0}) {
            double u2 = axis_u ? p.u + sgn * h : p.u, m2 = axis_u ? p.mu : p.mu + sgn * h;
            if (u2 < 0 || m2 < 0) continue;
            Probe r = probe_core(m, u2, m2, p.ov, false, false);
            if (r.status == "OPTIMAL") return J(sgn * (r.v - base.v) / h);
        }
        return J(nullptr);
    };
    out.set("dv_du", fd(true)).set("dv_dmu", fd(false));
    std::vector<double> lb, ub;
    operating_bounds(m, p.u, p.mu, p.ov, lb, ub);
    std::vector<double> c(m.n(), 0.0);
    c[m.prod] = 1.0;
    Sol sol = solve_flux(m, c, lb, ub, true);
    J bind = J::array();
    for (size_t j = 0; j < m.n(); ++j) {
        double v = sol.flux[j];
        const char* kinds[2] = {"lower", "upper"};
        double bounds[2] = {lb[j], ub[j]};
        for (int q = 0; q < 2; ++q) {
            double bd = bounds[q];
            if (std::isfinite(bd) && std::fabs(bd) < BIG_M - 1 && std::fabs(v - bd) <= 1e-7 * std::max(1.0, std::fabs(bd))) {
                J b = J::object();
                b.set("reaction", m.rxns[j]).set("kind", kinds[q]).set("bound", bd).set("flux", v);
                bind.push(b);
            }
        }
    }
    out.set("binding_constraints", bind);
    J mdf = mdf_analysis(m, sol.flux, true);
    out.set("mdf_status", mdf.at("status")).set("mdf_kj_mol", mdf.at("mdf_kj_mol"));
    out.set("mdf_shadow_prices", mdf.get("shadow_prices") ? mdf.at("shadow_prices") : J::object());
    return {out, base.dom};
}

static FnOut fn_bound_scan(const Model& m, const J& args) {
    std::vector<double> lv{0.0, 0.25, 0.5};
    const J* lj = args.get("levels");
    if (lj) {
        if (lj->t != J::Arr || lj->a.empty() || lj->a.size() > 8) throw SimErr{"BAD_ARGUMENT", "levels must be a list of 1-8 capacity fractions in [0, 1)"};
        lv.clear();
        for (auto& e : lj->a) {
            if (e.t != J::Num || !std::isfinite(e.n) || !(e.n >= 0.0 && e.n < 1.0)) throw SimErr{"BAD_ARGUMENT", "levels must be capacity fractions in [0, 1)"};
            lv.push_back(e.n);
        }
    }
    double uptake = num(args, "glucose_uptake", m.uptake_max, 0.0, 1000.0), mu = num(args, "mu_min", m.mu_floor, 0.0, 10.0);
    Probe base = probe_core(m, uptake, mu, {}, false, false);
    J jl = J::array();
    for (double f : lv) jl.push(f);
    J out = J::object();
    out.set("glucose_uptake", uptake).set("mu_min", mu).set("levels", jl).set("baseline_v_prod_max", base.json.at("v_prod_max")).set("baseline_status", base.status)
       .set("reactions", J::array()).set("attenuation", "flux capacity of one reaction limited to level x its sealed reference flux");
    if (base.status != "OPTIMAL") return {out, base.dom};
    std::vector<double> lb0, ub0;
    operating_bounds(m, uptake, mu, {}, lb0, ub0);
    std::vector<double> c(m.n(), 0.0);
    c[m.prod] = 1.0;
    J reactions = J::array();
    for (size_t j = 0; j < m.n(); ++j) {
        double r = m.refflux[j];
        if (m.is_ex[j] || std::fabs(r) <= ACTIVE_EPS) continue;
        J cells = J::array();
        bool ko_infeasible = false;
        for (size_t q = 0; q < lv.size(); ++q) {
            std::vector<double> lb = lb0, ub = ub0;
            if (r > 0) ub[j] = std::min(ub[j], lv[q] * r); else lb[j] = std::max(lb[j], lv[q] * r);
            Sol sol = solve_flux(m, c, lb, ub, true);
            J cell = J::object();
            cell.set("level", lv[q]).set("fba_status", sol.status);
            cell.set("v_prod_max", sol.status == "OPTIMAL" ? J(sol.obj) : J(nullptr));
            cell.set("retention", (sol.status == "OPTIMAL" && base.v != 0.0) ? J(sol.obj / base.v) : J(nullptr));
            cells.push(cell);
            if (q == 0 && lv[0] == 0.0 && sol.status != "OPTIMAL") ko_infeasible = true;
        }
        J rr = J::object();
        rr.set("rxn_id", m.rxns[j]).set("reference_flux", r).set("cells", cells).set("essential", ko_infeasible);
        reactions.push(rr);
    }
    out.set("reactions", reactions);
    return {out, base.dom};
}

static FnOut fn_pareto(const Model& m, const J& args) {
    double uptake = num(args, "glucose_uptake", m.uptake_max, 0.0, 1000.0);
    size_t n = int_arg(args, "n_points", 9, 2, 101);
    std::vector<double> lb, ub;
    operating_bounds(m, uptake, 0.0, {}, lb, ub);
    std::vector<double> c(m.n(), 0.0);
    c[m.atpm] = 1.0;
    Sol top = solve_flux(m, c, lb, ub, true);
    if (top.status != "OPTIMAL" || m.gam <= 0) {
        J o = J::object();
        o.set("glucose_uptake", uptake).set("mu_max", nullptr).set("points", J::array()).set("fba_status", top.status);
        return {o, check_domain(m, uptake, m.mu_floor, {})};
    }
    double mu_max = std::max(0.0, (top.obj - m.ngam) / m.gam);
    double mu_lo = num(args, "mu_lo", m.mu_floor, 0.0, 10.0), mu_hi = num(args, "mu_hi", mu_max, 0.0, 10.0);
    J pts = J::array();
    std::vector<Dom> checks;
    for (size_t k = 0; k < n; ++k) {
        double mu = mu_lo + (mu_hi - mu_lo) * (double)k / (double)(n - 1);
        Probe p = probe_core(m, uptake, mu, {}, false, false);
        J o = J::object();
        o.set("mu", mu).set("fba_status", p.status).set("v_prod", std::isfinite(p.v) ? J(p.v) : J(nullptr)).set("domain_status", dom_tag(p.dom));
        pts.push(o);
        checks.push_back(p.dom);
    }
    J o = J::object();
    o.set("glucose_uptake", uptake).set("mu_max", mu_max).set("mu_lo", mu_lo).set("mu_hi", mu_hi).set("points", pts).set("fba_status", "OPTIMAL");
    return {o, merge_domain(checks, "frontier points")};
}

struct RxnTerm {
    double av;
    std::vector<std::pair<size_t, double>> subs, prods;
};

static FnOut fn_trajectory(const Model& m, const J& args) {
    if (!m.ode_vol || !m.has("ODE_PDE")) throw SimErr{"SIM_FUNCTION_DISABLED", "trajectory requires the ODE_PDE archetype, which is not active for this certified model"};
    double vol = *m.ode_vol;
    double t_end = num(args, "t_end_h", 0.002, 1e-6, 10.0);
    size_t steps = int_arg(args, "steps", 200, 4, 5000);
    double pert = num(args, "perturbation", 0.5, 0.05, 20.0);
    double scale = num(args, "flux_scale", 1.0, 0.0, 10.0);
    std::vector<size_t> pools;
    for (size_t i = 0; i < m.species.size(); ++i) {
        if (contains(m.act_one, m.species[i])) continue;
        double f = 0.0;
        for (size_t j = 0; j < m.n(); ++j) for (auto& kv : m.col_terms[j]) if (kv.first == i) f += std::fabs(kv.second) * std::fabs(m.refflux[j]);
        if (0.5 * f > ACTIVE_EPS) pools.push_back(i);
    }
    const size_t np = pools.size();
    std::vector<double> ref_x;
    for (size_t i : pools) ref_x.push_back(1e3 * std::sqrt(m.conc[i].first * m.conc[i].second));
    std::vector<double> v(m.n());
    for (size_t j = 0; j < m.n(); ++j) v[j] = scale * m.refflux[j];
    std::vector<RxnTerm> terms;
    for (size_t j = 0; j < m.n(); ++j) {
        if (std::fabs(v[j]) <= ACTIVE_EPS) continue;
        double d = v[j] > 0 ? 1.0 : -1.0;
        RxnTerm t;
        t.av = std::fabs(v[j]);
        for (auto& kv : m.col_terms[j]) {
            auto it = std::find(pools.begin(), pools.end(), kv.first);
            if (it == pools.end()) continue;
            double s = d * kv.second;
            size_t k = (size_t)(it - pools.begin());
            if (s < 0) t.subs.emplace_back(k, std::fabs(s)); else t.prods.emplace_back(k, std::fabs(s));
        }
        terms.push_back(std::move(t));
    }
    auto pd = [&](const std::vector<double>& x, std::vector<double>& P, std::vector<double>& D) {
        P.assign(np, 0.0);
        D.assign(np, 0.0);
        for (auto& t : terms) {
            double r = t.av;
            for (auto& kv : t.subs) r *= (kv.second != 1.0) ? std::pow(x[kv.first] / ref_x[kv.first], kv.second) : (x[kv.first] / ref_x[kv.first]);
            for (auto& kv : t.prods) P[kv.first] += kv.second * r / vol;
            for (auto& kv : t.subs) D[kv.first] += kv.second * r / vol;
        }
    };
    std::vector<double> x(np);
    for (size_t k = 0; k < np; ++k) x[k] = pert * ref_x[k];
    double dt = t_end / (double)steps;
    size_t every = std::max<size_t>(1, steps / 40);
    J times = J::array();
    times.push(0.0);
    double min_val = INF;
    for (double xv : x) min_val = std::min(min_val, xv);
    std::vector<double> p0, d0, p1, d1, y1(np);
    for (size_t s = 0; s < steps; ++s) {
        pd(x, p0, d0);
        for (size_t k = 0; k < np; ++k) y1[k] = (x[k] + dt * p0[k]) / (1.0 + dt * d0[k] / x[k]);
        pd(y1, p1, d1);
        std::vector<double> xn(np);
        for (size_t k = 0; k < np; ++k) xn[k] = (x[k] + dt * 0.5 * (p0[k] + p1[k])) / (1.0 + dt * 0.5 * (d0[k] + d1[k]) / y1[k]);
        x = xn;
        for (double xv : x) min_val = std::min(min_val, xv);
        if ((s + 1) % every == 0 || s == steps - 1) times.push((double)(s + 1) * dt);
    }
    std::vector<double> pr, dr;
    pd(ref_x, pr, dr);
    double rho = INF;
    for (size_t k = 0; k < np; ++k) rho = std::min(rho, dr[k] / ref_x[k]);
    if (!std::isfinite(rho)) rho = 0.0;
    J fin = J::object(), refs = J::object(), names = J::array();
    double maxdev = 0.0, resid = 0.0;
    for (size_t k = 0; k < np; ++k) {
        fin.set(m.species[pools[k]], x[k]);
        refs.set(m.species[pools[k]], ref_x[k]);
        names.push(m.species[pools[k]]);
        maxdev = std::max(maxdev, std::fabs(x[k] - ref_x[k]) / ref_x[k]);
        resid = std::max(resid, std::fabs(pr[k] - dr[k]));
    }
    Dom dom = check_domain(m, std::fabs(v[m.feed]), m.mu_floor, {});
    J o = J::object();
    o.set("t_end_h", t_end).set("steps", steps).set("perturbation", pert).set("flux_scale", scale).set("integrator", "MPRK22(1.0)").set("pools", names)
     .set("reference_mM", refs).set("final_mM", fin).set("times_h", times).set("series", J::object()).set("max_rel_deviation_final", maxdev)
     .set("min_value_mM", min_val).set("positivity_ok", min_val > 0.0).set("min_rho_conv", rho).set("rho_conv_ok", rho > 0.05)
     .set("steady_state_residual_mM_h", resid);
    return {o, dom};
}

static J info(const Model& m) {
    bool ode = m.ode_vol.has_value() && m.has("ODE_PDE");
    J fns = J::array();
    for (const char* n : {"info", "probe", "sweep_1d", "sweep_2d", "sensitivity", "bound_scan", "trajectory", "pareto_query", "batch"}) {
        J f = J::object();
        bool dis = std::string(n) == "trajectory" && !ode;
        f.set("name", n).set("enabled", !dis).set("reason", dis ? "Trajectory requires the ODE_PDE archetype, which is not active for this certified model." : "");
        fns.push(f);
    }
    J arch = J::array();
    for (auto& a : m.archetypes) arch.push(a);
    J box = J::object(), ur = J::array(), mr = J::array();
    ur.push(0.0).push(m.uptake_max);
    mr.push(m.mu_floor).push(nullptr);
    box.set("glucose_uptake", ur).set("mu_min", mr).set("reaction_bounds", "no sealed bound may be widened");
    J o = J::object();
    o.set("schema", "biofax.sim_archive.v1").set("model_seal", m.seal).set("chassis_profile", m.chassis).set("init_lock_seal", m.init_lock_seal)
     .set("n_reactions", m.n()).set("n_species", m.species.size()).set("feedstock", m.feedstock).set("product", m.product).set("archetypes", arch)
     .set("functions", fns).set("domain_box", box).set("ecm_enabled", false).set("target", "cpp20")
     .set("growth_model", m.gam > 0.0 ? "gam_atp_proxy" : "none").set("mu_min_binding", m.gam > 0.0);
    return o;
}

// ------------------------------------------------------------------------------------- math_eval (total functions)
// The 25-operator math registry as a total function over a JSON AST (mirrors portable_math.py / hybrid_eval.rs op for op).
// A mathematical failure is a typed *result*; only a malformed request is a BAD_ARGUMENT.
static double eval_math_node(const J& node, const std::map<std::string, double>& env, int depth) {
    using biofax_math::MathError;
    using biofax_math::MathErrorCode;
    if (depth > biofax_math::MAX_DEPTH) throw MathError(MathErrorCode::UnsupportedOperator, "<deep>", "AST nested deeper than 64");
    const J* opj = node.t == J::Obj ? node.get("op") : nullptr;
    if (!opj || opj->t != J::Str) throw MathError(MathErrorCode::UnsupportedOperator, "<node>", "AST node must be an object with a string `op`");
    const std::string& op = opj->s;
    size_t lo = 0, hi = 0;
    if (!biofax_math::arity(op, lo, hi)) {
        const std::string shown = op.substr(0, 64);
        throw MathError(MathErrorCode::UnsupportedOperator, shown, "unsupported operator '" + shown + "'");
    }
    if (op == "const") {
        const J* v = node.get("value");
        if (!v || v->t != J::Num) throw MathError(MathErrorCode::UnsupportedOperator, op, "const needs a numeric `value`");
        if (!std::isfinite(v->n)) throw SimErr{"BAD_ARGUMENT", "numeric literal in the AST overflows a finite double"};
        return v->n;
    }
    if (op == "var") {
        const J* nm = node.get("name");
        if (!nm || nm->t != J::Str || nm->s.empty()) throw MathError(MathErrorCode::UnsupportedOperator, op, "var needs a non-empty `name`");
        auto it = env.find(nm->s);
        if (it == env.end()) throw MathError(MathErrorCode::DomainViolation, op, "unbound variable '" + nm->s + "'");
        return it->second;
    }
    const J* aj = node.get("args");
    if (!aj || aj->t != J::Arr || aj->a.size() < lo || aj->a.size() > hi)
        throw MathError(MathErrorCode::UnsupportedOperator, op, "op '" + op + "' needs " + std::to_string(lo) + ".." + std::to_string(hi) + " args, got " + (aj && aj->t == J::Arr ? std::to_string(aj->a.size()) : std::string("none")));
    std::vector<double> vals;
    vals.reserve(aj->a.size());
    for (const J& k : aj->a) vals.push_back(eval_math_node(k, env, depth + 1));
    return biofax_math::combine(op, vals);
}

static J math_eval(const J& args) {
    const J* ast = args.get("ast");
    if (!ast) throw SimErr{"BAD_ARGUMENT", "math_eval needs args.ast (a JSON AST object)"};
    std::map<std::string, double> env;
    if (const J* e = args.get("env")) {
        if (e->t != J::Obj) throw SimErr{"BAD_ARGUMENT", "math_eval args.env must be an object {name: number}"};
        for (const auto& kv : e->o) {
            if (kv.second.t != J::Num || !std::isfinite(kv.second.n)) throw SimErr{"BAD_ARGUMENT", "math_eval env['" + kv.first + "'] must be a finite number"};
            env[kv.first] = kv.second.n;
        }
    }
    J res = J::object();
    try {
        const double v = eval_math_node(*ast, env, 0);
        res.set("status", "OK").set("value", v);
    } catch (const biofax_math::MathError& e) {
        J err = J::object();
        err.set("code", biofax_math::code_name(e.code)).set("op", e.op).set("detail", e.detail).set("escalatable", e.escalatable);
        res.set("status", "ERROR").set("error", err);
    }
    return res;
}

static J handle(const Model& m, const J& req) {
    if (req.t != J::Obj) throw SimErr{"BAD_REQUEST", "request must be a JSON object"};
    const J* fj = req.get("function");
    std::string fname = (fj && fj->t == J::Str) ? fj->s : "";
    J empty = J::object();
    const J* aj = req.get("args");
    if (aj && !aj->is_null() && aj->t != J::Obj) throw SimErr{"BAD_REQUEST", "args must be an object"};
    const J& args = (aj && aj->t == J::Obj) ? *aj : empty;
    J out = J::object();
    if (fname == "info") {
        Dom d;
        out.set("ok", true).set("function", "info").set("domain_status", IN_DOMAIN).set("domain_check", dom_json(d)).set("result", info(m)).set("model_seal", m.seal);
        return out;
    }
    if (fname == "batch") {
        const J* rq = args.get("requests");
        if (!rq || rq->t != J::Arr) throw SimErr{"BAD_REQUEST", "batch needs args.requests (list)"};
        J resps = J::array();
        for (auto& r : rq->a) {
            try {
                resps.push(handle(m, r));
            } catch (const SimErr& e) {
                J er = J::object(), body = J::object();
                body.set("code", e.code).set("message", e.msg);
                const J* f2 = r.get("function");
                er.set("ok", false).set("function", f2 ? *f2 : J(nullptr)).set("error", body);
                resps.push(er);
            }
        }
        out.set("ok", true).set("function", "batch").set("responses", resps).set("model_seal", m.seal);
        return out;
    }
    if (fname == "math_eval") {
        out.set("ok", true).set("function", "math_eval").set("result", math_eval(args)).set("model_seal", m.seal);
        return out;
    }
    FnOut r;
    if (fname == "probe") r = fn_probe(m, args);
    else if (fname == "sweep_1d") r = fn_sweep_1d(m, args);
    else if (fname == "sweep_2d") r = fn_sweep_2d(m, args);
    else if (fname == "sensitivity") r = fn_sensitivity(m, args);
    else if (fname == "bound_scan") r = fn_bound_scan(m, args);
    else if (fname == "trajectory") r = fn_trajectory(m, args);
    else if (fname == "pareto_query") r = fn_pareto(m, args);
    else throw SimErr{"UNKNOWN_FUNCTION", "unknown function '" + fname + "'"};
    out.set("ok", true).set("function", fname).set("domain_status", dom_tag(r.dom)).set("domain_check", dom_json(r.dom)).set("result", r.result).set("model_seal", m.seal);
    return out;
}

static void fail_json(const std::string& code, const std::string& msg) {
    J body = J::object(), o = J::object();
    body.set("code", code).set("message", msg);
    o.set("ok", false).set("error", body);
    std::string s;
    dump(o, s);
    std::fputs(s.c_str(), stdout);
}

int main() {
    std::string raw((std::istreambuf_iterator<char>(std::cin)), std::istreambuf_iterator<char>());
    try {
        Model m = load_model();
        Parser p(raw);
        J req = p.parse();
        J resp = handle(m, req);
        std::string s;
        dump(resp, s);
        std::fputs(s.c_str(), stdout);
        return 0;
    } catch (const SimErr& e) {
        fail_json(e.code, e.msg);
        return 2;
    } catch (const std::exception& e) {
        fail_json("BAD_REQUEST", e.what());
        return 2;
    }
}
