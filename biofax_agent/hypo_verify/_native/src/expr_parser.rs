//! Zero-eval Pratt expression parser for BioIR algebraic and kinetic expressions.

#[derive(Debug, Clone, PartialEq)]
pub enum Expr {
    Num(f64),
    Var(String),
    UnaryNeg(Box<Expr>),
    Binary(char, Box<Expr>, Box<Expr>),
    Call(String, Vec<Expr>),
}

#[derive(Debug, Clone, PartialEq)]
enum Tok {
    Num(f64),
    Ident(String),
    Op(char),
    LParen,
    RParen,
    Comma,
}

fn tokenize(input: &str) -> Result<Vec<Tok>, String> {
    let mut toks = Vec::new();
    let chars: Vec<char> = input.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        if c.is_whitespace() {
            i += 1;
        } else if c.is_ascii_digit() || c == '.' {
            let start = i;
            while i < chars.len() && (chars[i].is_ascii_digit() || chars[i] == '.' || chars[i] == 'e' || chars[i] == 'E') {
                if (chars[i] == 'e' || chars[i] == 'E') && i + 1 < chars.len() && (chars[i + 1] == '+' || chars[i + 1] == '-') {
                    i += 2;
                } else {
                    i += 1;
                }
            }
            let s: String = chars[start..i].iter().collect();
            let v: f64 = s.parse().map_err(|_| format!("Invalid number: {s}"))?;
            toks.push(Tok::Num(v));
        } else if c.is_ascii_alphabetic() || c == '_' {
            let start = i;
            while i < chars.len() && (chars[i].is_ascii_alphanumeric() || chars[i] == '_') {
                i += 1;
            }
            toks.push(Tok::Ident(chars[start..i].iter().collect()));
        } else if matches!(c, '+' | '-' | '*' | '/' | '^') {
            toks.push(Tok::Op(c));
            i += 1;
        } else if c == '(' {
            toks.push(Tok::LParen);
            i += 1;
        } else if c == ')' {
            toks.push(Tok::RParen);
            i += 1;
        } else if c == ',' {
            toks.push(Tok::Comma);
            i += 1;
        } else {
            return Err(format!("Unexpected character: {c}"));
        }
    }
    Ok(toks)
}

pub fn parse_expr(input: &str) -> Result<Expr, String> {
    let toks = tokenize(input)?;
    let mut pos = 0;
    let expr = parse_bp(&toks, &mut pos, 0)?;
    if pos != toks.len() {
        return Err("Trailing tokens in expression".into());
    }
    Ok(expr)
}

fn prec(op: char) -> u8 {
    match op {
        '+' | '-' => 1,
        '*' | '/' => 2,
        '^' => 3,
        _ => 0,
    }
}

fn parse_bp(toks: &[Tok], pos: &mut usize, min_bp: u8) -> Result<Expr, String> {
    let mut lhs = match toks.get(*pos) {
        Some(Tok::Num(v)) => {
            *pos += 1;
            Expr::Num(*v)
        }
        Some(Tok::Ident(name)) => {
            let n = name.clone();
            *pos += 1;
            if matches!(toks.get(*pos), Some(Tok::LParen)) {
                *pos += 1;
                let mut args = Vec::new();
                if !matches!(toks.get(*pos), Some(Tok::RParen)) {
                    loop {
                        args.push(parse_bp(toks, pos, 0)?);
                        if matches!(toks.get(*pos), Some(Tok::Comma)) {
                            *pos += 1;
                        } else {
                            break;
                        }
                    }
                }
                if !matches!(toks.get(*pos), Some(Tok::RParen)) {
                    return Err("Expected ')'".into());
                }
                *pos += 1;
                Expr::Call(n, args)
            } else {
                Expr::Var(n)
            }
        }
        Some(Tok::Op('-')) => {
            *pos += 1;
            Expr::UnaryNeg(Box::new(parse_bp(toks, pos, 4)?))
        }
        Some(Tok::LParen) => {
            *pos += 1;
            let e = parse_bp(toks, pos, 0)?;
            if !matches!(toks.get(*pos), Some(Tok::RParen)) {
                return Err("Expected ')'".into());
            }
            *pos += 1;
            e
        }
        _ => return Err("Unexpected token in expression".into()),
    };

    while let Some(Tok::Op(op)) = toks.get(*pos) {
        let p = prec(*op);
        if p < min_bp {
            break;
        }
        let op_c = *op;
        *pos += 1;
        let rhs = parse_bp(toks, pos, if op_c == '^' { p } else { p + 1 })?;
        lhs = Expr::Binary(op_c, Box::new(lhs), Box::new(rhs));
    }
    Ok(lhs)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_michaelis_menten() {
        let e = parse_expr("michaelis_menten(S, Vmax, Km) + 1.5 * x").unwrap();
        assert!(matches!(e, Expr::Binary('+', _, _)));
    }
}
