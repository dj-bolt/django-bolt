//! PostgreSQL text search. Eligibility checks exact Django contrib classes
//! and their hooks before this module sees the resolved expressions.
use super::*;
use ahash::AHashSet;

impl<'py> Compiler<'py> {
    pub(super) fn search_expr(&self, kind: &str, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        match kind {
            "PostgresSearchVectorExact" | "PostgresSearchLookup" => {
                return self.search_lookup(node, kind);
            }
            "PostgresSearchConfig" => {
                let mut sql = self.expr(&node.getattr(intern!(py, "config"))?)?;
                sql.text.push_str("::regconfig");
                return Ok(sql);
            }
            "PostgresCombinedSearchVector"
            | "PostgresCombinedSearchQuery"
            | "PostgresCombinedLexeme" => {
                return self.combined_search(kind, node);
            }
            "PostgresLexeme" => {
                let mut param = String::new();
                self.push_lexeme(node, &mut param)?;
                return Ok(Sql::parameter(PyString::new(py, &param).into_any()));
            }
            "PostgresTrigramSimilar"
            | "PostgresTrigramWordSimilar"
            | "PostgresTrigramStrictWordSimilar" => {
                let op = match kind {
                    "PostgresTrigramSimilar" => "%%",
                    "PostgresTrigramWordSimilar" => "%%>",
                    _ => "%%>>",
                };
                if !node.getattr(intern!(py, "postgres_operator"))?.eq(op)? {
                    return Err(Error::Unsupported);
                }
                let transforms = node
                    .getattr(intern!(py, "bilateral_transforms"))?
                    .cast_exact::<PyList>()?
                    .len();
                let lhs = node.getattr(intern!(py, "lhs"))?;
                let rhs = node.getattr(intern!(py, "rhs"))?;
                let mut sql = self.lookup_lhs(&lhs, &self.kind(&lhs)?)?;
                write!(sql.text, " {op} ").unwrap();
                let direct = !rhs.hasattr(intern!(py, "as_sql"))?;
                sql.append(self.transformed_rhs(node, &lhs, &rhs, direct, transforms)?);
                return Ok(sql);
            }
            _ => {}
        }
        let sources = node.getattr(intern!(py, "source_expressions"))?;
        let function = match kind {
            "PostgresSearchVector" => {
                let config = node.getattr(intern!(py, "config"))?;
                let mut sql = self.start_vector(&config)?;
                for (index, source) in sources.try_iter()?.enumerate() {
                    if index != 0 {
                        sql.text.push_str(" || ' ' || ");
                    }
                    sql.append(self.coalesce_text(&source?)?);
                }
                sql.text.push(')');
                let weight = node.getattr(intern!(py, "weight"))?;
                if !weight.is_none() {
                    sql.text.insert_str(0, "setweight(");
                    sql.text.push_str(", ");
                    sql.append(self.expr(&weight)?);
                    sql.text.push(')');
                }
                return Ok(sql);
            }
            "PostgresSearchQuery" => {
                let function = node.getattr(intern!(py, "function"))?;
                match function.cast_exact::<PyString>()?.to_str()? {
                    "plainto_tsquery" => "plainto_tsquery",
                    "phraseto_tsquery" => "phraseto_tsquery",
                    "websearch_to_tsquery" => "websearch_to_tsquery",
                    "to_tsquery" => "to_tsquery",
                    _ => return Err(Error::Unsupported),
                }
            }
            "PostgresSearchRank" => {
                let function = node.getattr(intern!(py, "function"))?;
                match function.cast_exact::<PyString>()?.to_str()? {
                    "ts_rank" => "ts_rank",
                    "ts_rank_cd" => "ts_rank_cd",
                    _ => return Err(Error::Unsupported),
                }
            }
            "PostgresSearchHeadline" => "ts_headline",
            _ => return Err(Error::Unsupported),
        };
        let mut sql = Sql::new(format!("{function}("));
        sql.append(self.function_args(kind, &sources)?);
        if kind == "PostgresSearchHeadline" {
            let options = node.getattr(intern!(py, "options"))?;
            let options = options.cast_exact::<PyDict>()?;
            if !options.is_empty() {
                sql.text.push_str(", ");
                sql.bind(PyString::new(py, &headline_options(options)?).into_any());
            }
        }
        sql.text.push(')');
        if kind == "PostgresSearchQuery" && search_flag(&node.getattr(intern!(py, "invert"))?)? {
            sql.text.insert_str(0, "!!(");
            sql.text.push(')');
        }
        Ok(sql)
    }

    fn start_vector(&self, config: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let mut sql = Sql::new("to_tsvector(");
        if !config.is_none() {
            sql.append(self.expr(config)?);
            sql.text.push_str(", ");
        }
        Ok(sql)
    }

    // SearchLookup creates a vector on ordinary text columns. A vector
    // comparison against a string or lexeme inherits the vector's config.
    fn search_lookup(&self, node: &Bound<'py, PyAny>, kind: &str) -> Result<Sql<'py>> {
        let py = self.py;
        if node
            .getattr(intern!(py, "bilateral_transforms"))?
            .is_truthy()?
        {
            return Err(Error::Unsupported);
        }
        let lhs = node.getattr(intern!(py, "lhs"))?;
        let rhs = node.getattr(intern!(py, "rhs"))?;
        let config = intern!(py, "config");
        let wrap_vector = kind == "PostgresSearchLookup"
            && match self.kind(&lhs.getattr(intern!(py, "output_field"))?) {
                Ok(name) => name != "PostgresSearchVectorField",
                Err(Error::Unsupported) => true, // Ordinary text fields have no expression tag.
                Err(other) => return Err(other),
            };
        let inherited = if wrap_vector { &rhs } else { &lhs }.getattr_opt(config)?;
        let inherited = inherited.unwrap_or_else(|| py.None().into_bound(py));
        let mut sql = if wrap_vector {
            let mut sql = self.start_vector(&inherited)?;
            sql.append(self.coalesce_text(&lhs)?);
            sql.text.push(')');
            sql
        } else {
            self.lookup_lhs(&lhs, &self.kind(&lhs)?)?
        };
        sql.text.push_str(" @@ ");
        let expression = rhs.hasattr(intern!(py, "as_sql"))?;
        let kind = expression.then(|| self.kind(&rhs)).transpose()?;
        let right = kind.as_deref().unwrap_or_default();
        if matches!(right, "PostgresSearchQuery" | "PostgresCombinedSearchQuery") {
            sql.append(self.lookup_rhs(node, &rhs, false)?);
        } else {
            sql.text.push_str(
                if matches!(right, "PostgresLexeme" | "PostgresCombinedLexeme") {
                    "(to_tsquery("
                } else {
                    "(plainto_tsquery("
                },
            );
            if !inherited.is_none() {
                sql.append(self.expr(&inherited)?);
                sql.text.push_str(", ");
            }
            sql.append(if expression {
                self.function_arg(&rhs)?
            } else {
                self.constant(&rhs)?
            });
            sql.text.push_str("))");
        }
        Ok(sql)
    }

    // A combined lexeme is a single bound value. Combined queries and
    // vectors instead emit SQL with each leaf's own parameters. Walk both
    // forms in order, without copying the growing left subtree at each step.
    fn combined_search(&self, kind: &str, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        enum Part<'py> {
            Node(Bound<'py, PyAny>),
            Operator(&'static str),
            Close(usize),
        }

        let py = self.py;
        let combined = node.get_type();
        let lexemes = kind == "PostgresCombinedLexeme";
        let mut active = AHashSet::new();
        let mut pending = vec![Part::Node(node.clone())];
        let mut sql = Sql::default();
        while let Some(part) = pending.pop() {
            let node = match part {
                Part::Node(node) => node,
                Part::Operator(op) => {
                    sql.text.push_str(op);
                    continue;
                }
                Part::Close(id) => {
                    // Shared subexpressions are legal outside the active path.
                    active.remove(&id);
                    sql.text.push(')');
                    continue;
                }
            };
            if !node.get_type().is(&combined) {
                if lexemes {
                    if self.kind(&node)? != "PostgresLexeme" {
                        return Err(Error::Unsupported);
                    }
                    self.push_lexeme(&node, &mut sql.text)?;
                } else {
                    sql.append(self.expr(&node)?);
                }
                continue;
            }
            let id = node.as_ptr() as usize;
            if !active.insert(id) {
                return Err(Error::Unsupported);
            }
            let connector = node.getattr(intern!(py, "connector"))?;
            let op = match (kind, connector.cast_exact::<PyString>()?.to_str()?) {
                ("PostgresCombinedLexeme", "&") => " & ",
                ("PostgresCombinedLexeme", "|") => " | ",
                ("PostgresCombinedSearchQuery", "&&") => " && ",
                ("PostgresCombinedSearchQuery" | "PostgresCombinedSearchVector", "||") => " || ",
                _ => return Err(Error::Unsupported),
            };
            sql.text.push('(');
            pending.push(Part::Close(id));
            pending.push(Part::Node(node.getattr(intern!(py, "rhs"))?));
            pending.push(Part::Operator(op));
            pending.push(Part::Node(node.getattr(intern!(py, "lhs"))?));
        }
        if lexemes {
            return Ok(Sql::parameter(PyString::new(py, &sql.text).into_any()));
        }
        Ok(sql)
    }

    fn push_lexeme(&self, node: &Bound<'py, PyAny>, term: &mut String) -> Result<()> {
        let py = self.py;
        let value = node.getattr(intern!(py, "value"))?;
        // Eligibility has already checked non-plain strings, including
        // SafeString. Read the Unicode payload without calling __str__.
        let value = value.cast::<PyString>()?.to_str()?;
        term.reserve(value.len() + 6);
        if search_flag(&node.getattr(intern!(py, "invert"))?)? {
            term.push('!');
        }
        term.push('\'');
        let mut space = None;
        for c in value.chars() {
            let c = if "'\0[]()|&:*!@<>\\".contains(c) {
                ' '
            } else {
                c
            };
            if c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c) {
                if !term.ends_with('\'') {
                    space = Some(if space.is_some() { ' ' } else { c });
                }
            } else {
                if let Some(sep) = space.take() {
                    term.push(sep);
                }
                term.push(c);
            }
        }
        if term.ends_with('\'') {
            return Err(Error::Unsupported);
        }
        term.push('\'');
        let prefix = search_flag(&node.getattr(intern!(py, "prefix"))?)?;
        let weight = node.getattr(intern!(py, "weight"))?;
        if prefix || !weight.is_none() {
            term.push(':');
            if prefix {
                term.push('*');
            }
            if !weight.is_none() {
                let label = weight.cast::<PyString>()?.to_str()?;
                if !matches!(label, "a" | "A" | "b" | "B" | "c" | "C" | "d" | "D") {
                    return Err(Error::Unsupported);
                }
                term.push_str(label);
            }
        }
        Ok(())
    }
}

// SearchQuery and Lexeme test these flags for truthiness. Never invoke a
// user-defined __bool__ or __len__ while building a query on the event loop.
fn search_flag(value: &Bound<'_, PyAny>) -> Result<bool> {
    if let Ok(flag) = value.cast_exact::<PyBool>() {
        return Ok(flag.is_true());
    }
    if value.is_none()
        || value.is_exact_instance_of::<PyInt>()
        || value.is_exact_instance_of::<pyo3::types::PyFloat>()
        || value.is_exact_instance_of::<PyString>()
    {
        return Ok(value.is_truthy()?);
    }
    Err(Error::Unsupported)
}

// Headline options use PostgreSQL's literal syntax inside one bound text
// argument. Do not acquire a blocking cursor to run connection.ops.compose_sql.
fn headline_options(options: &Bound<'_, PyDict>) -> Result<String> {
    let mut output = String::new();
    for (key, value) in options.iter() {
        let key = key.cast_exact::<PyString>()?.to_str()?;
        if !matches!(
            key,
            "StartSel"
                | "StopSel"
                | "MaxWords"
                | "MinWords"
                | "ShortWord"
                | "HighlightAll"
                | "MaxFragments"
                | "FragmentDelimiter"
        ) {
            return Err(Error::Unsupported);
        }
        if !output.is_empty() {
            output.push_str(", ");
        }
        write!(output, "{key}=").unwrap();
        if let Ok(text) = value.cast_exact::<PyString>() {
            let text = text.to_str()?;
            if text.contains('\0') {
                return Err(Error::Unsupported);
            }
            if text.contains('\\') {
                output.push_str(" E");
            }
            output.push('\'');
            for c in text.chars() {
                if c == '\'' || c == '\\' {
                    output.push(c);
                }
                output.push(c);
            }
            output.push('\'');
        } else if let Ok(flag) = value.cast_exact::<PyBool>() {
            output.push_str(if flag.is_true() { "true" } else { "false" });
        } else if let Ok(number) = value.cast_exact::<PyInt>() {
            let number = number.extract::<i64>()?;
            if number < 0 {
                output.push(' ');
            }
            write!(output, "{number}").unwrap();
        } else {
            return Err(Error::Unsupported);
        }
    }
    Ok(output)
}
