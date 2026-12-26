# Excel function coverage

gridcalc has 481 Excel functions. They work in EXCEL and HYBRID mode. A missing one gives `#NAME?`; `gridcalc book.xlsx --check` lists each formula in a workbook whose result differs from Excel's ([Headless CLI](reference/cli.md#checking-against-excel)).

## Implemented

| Category | Functions |
|---|---|
| Aggregates | `SUM`, `AVERAGE`, `AVERAGEA`, `MIN`, `MINA`, `MAX`, `MAXA`, `COUNT`, `COUNTA`, `COUNTBLANK`, `MEDIAN`, `LARGE`, `SMALL`, `SUMPRODUCT`, `PRODUCT`, `SUBTOTAL`, `AGGREGATE` |
| Conditional aggregates | `SUMIF`, `COUNTIF`, `AVERAGEIF`, `SUMIFS`, `COUNTIFS`, `AVERAGEIFS`, `MAXIFS`, `MINIFS` |
| Logical | `IF`, `AND`, `OR`, `NOT`, `IFERROR`, `IFS`, `SWITCH`, `IFNA`, `XOR`, `TRUE`, `FALSE` |
| Math | `ABS`, `INT`, `SQRT`, `SQRTPI`, `MOD`, `POWER`, `EXP`, `LN`, `LOG`, `LOG10`, `PI`, `SIGN`, `ROUND`, `ROUNDUP`, `ROUNDDOWN`, `CEILING`, `CEILING.MATH`, `CEILING.PRECISE`, `ISO.CEILING`, `FLOOR`, `FLOOR.MATH`, `FLOOR.PRECISE`, `MROUND`, `ODD`, `EVEN`, `FACT`, `FACTDOUBLE`, `GCD`, `LCM`, `TRUNC`, `QUOTIENT`, `COMBIN`, `COMBINA`, `PERMUT`, `PERMUTATIONA`, `MULTINOMIAL`, `SERIESSUM`, `SUMSQ`, `SUMX2MY2`, `SUMX2PY2`, `SUMXMY2` |
| Matrix | `MMULT`, `MINVERSE`, `MDETERM`, `MUNIT`, `TRANSPOSE` |
| Trigonometric | `SIN`, `COS`, `TAN`, `COT`, `SEC`, `CSC`, `ASIN`, `ACOS`, `ATAN`, `ATAN2`, `ACOT`, `RADIANS`, `DEGREES` |
| Hyperbolic | `SINH`, `COSH`, `TANH`, `COTH`, `SECH`, `CSCH`, `ASINH`, `ACOSH`, `ATANH`, `ACOTH` |
| Bitwise | `BITAND`, `BITOR`, `BITXOR`, `BITLSHIFT`, `BITRSHIFT` |
| Random (volatile) | `RAND`, `RANDBETWEEN`, `RANDARRAY` |
| Lookup | `VLOOKUP`, `HLOOKUP`, `INDEX`, `MATCH`, `XLOOKUP`, `XMATCH`, `CHOOSE`, `LOOKUP` |
| Reference | `ROW`, `COLUMN`, `ROWS`, `COLUMNS`, `ADDRESS`, `OFFSET`, `INDIRECT`, `FORMULATEXT`, `AREAS`, `SHEET`, `SHEETS`, `TRIMRANGE`, `HYPERLINK` |
| Dynamic arrays | `FILTER`, `SORT`, `SORTBY`, `UNIQUE`, `SEQUENCE`, `HSTACK`, `VSTACK`, `CHOOSEROWS`, `CHOOSECOLS`, `TAKE`, `DROP`, `EXPAND`, `TOROW`, `TOCOL`, `WRAPROWS`, `WRAPCOLS` |
| Lambda | `LET`, `LAMBDA`, `MAP`, `REDUCE`, `SCAN`, `BYROW`, `BYCOL`, `MAKEARRAY`, `ISOMITTED` |
| Text | `CONCAT`, `CONCATENATE`, `LEFT`, `RIGHT`, `MID`, `LEN`, `TRIM`, `UPPER`, `LOWER`, `PROPER`, `SUBSTITUTE`, `REPT`, `EXACT`, `FIND`, `SEARCH`, `REPLACE`, `TEXTJOIN`, `TEXTSPLIT`, `TEXTBEFORE`, `TEXTAFTER`, `REGEXTEST`, `REGEXEXTRACT`, `REGEXREPLACE`, `CHAR`, `CODE`, `UNICHAR`, `UNICODE`, `VALUE`, `NUMBERVALUE`, `TEXT`, `FIXED`, `DOLLAR`, `CLEAN`, `T`, `VALUETOTEXT`, `ARRAYTOTEXT`, `ENCODEURL` |
| Date and time | `NOW`, `TODAY`, `DATE`, `TIME`, `DATEVALUE`, `TIMEVALUE`, `YEAR`, `MONTH`, `DAY`, `HOUR`, `MINUTE`, `SECOND`, `WEEKDAY`, `WEEKNUM`, `ISOWEEKNUM`, `EDATE`, `EOMONTH`, `DATEDIF`, `DAYS`, `DAYS360`, `YEARFRAC`, `NETWORKDAYS`, `NETWORKDAYS.INTL`, `WORKDAY`, `WORKDAY.INTL` |
| Information | `ISNUMBER`, `ISTEXT`, `ISBLANK`, `ISERROR`, `ISNA`, `ISERR`, `ISLOGICAL`, `ISEVEN`, `ISODD`, `ISFORMULA`, `ISREF`, `ISNONTEXT`, `NA`, `N`, `TYPE`, `ERROR.TYPE`, `CELL` |
| Descriptive statistics | `STDEV`, `STDEV.S`, `STDEV.P`, `STDEVP`, `STDEVA`, `STDEVPA`, `VAR`, `VAR.S`, `VAR.P`, `VARP`, `VARA`, `VARPA`, `CORREL`, `PEARSON`, `COVAR`, `COVARIANCE.P`, `COVARIANCE.S`, `RANK`, `RANK.EQ`, `RANK.AVG`, `PERCENTILE`, `PERCENTILE.INC`, `PERCENTILE.EXC`, `PERCENTRANK`, `PERCENTRANK.INC`, `PERCENTRANK.EXC`, `QUARTILE`, `QUARTILE.INC`, `QUARTILE.EXC`, `MODE`, `MODE.SNGL`, `MODE.MULT`, `FREQUENCY`, `GEOMEAN`, `HARMEAN`, `TRIMMEAN`, `AVEDEV`, `DEVSQ`, `SKEW`, `SKEW.P`, `KURT`, `STANDARDIZE`, `FISHER`, `FISHERINV` |
| Regression and forecasting | `SLOPE`, `INTERCEPT`, `RSQ`, `STEYX`, `FORECAST`, `FORECAST.LINEAR`, `TREND`, `GROWTH`, `LINEST`, `LOGEST` |
| Distributions | `NORM.DIST`, `NORM.INV`, `NORM.S.DIST`, `NORM.S.INV`, `PHI`, `GAUSS`, `T.DIST`, `T.DIST.2T`, `T.DIST.RT`, `T.INV`, `T.INV.2T`, `F.DIST`, `F.DIST.RT`, `F.INV`, `F.INV.RT`, `CHISQ.DIST`, `CHISQ.DIST.RT`, `CHISQ.INV`, `CHISQ.INV.RT`, `GAMMA.DIST`, `GAMMA.INV`, `BETA.DIST`, `BETA.INV`, `LOGNORM.DIST`, `LOGNORM.INV`, `WEIBULL.DIST`, `BINOM.DIST`, `BINOM.DIST.RANGE`, `BINOM.INV`, `NEGBINOM.DIST`, `POISSON.DIST`, `EXPON.DIST`, `HYPGEOM.DIST`, `CONFIDENCE.NORM`, `CONFIDENCE.T`, `PROB` |
| Distributions, older names | `NORMDIST`, `NORMINV`, `NORMSDIST`, `NORMSINV`, `TDIST`, `TINV`, `FDIST`, `FINV`, `CHIDIST`, `CHIINV`, `GAMMADIST`, `GAMMAINV`, `BETADIST`, `BETAINV`, `LOGNORMDIST`, `LOGINV`, `WEIBULL`, `BINOMDIST`, `CRITBINOM`, `NEGBINOMDIST`, `HYPGEOMDIST`, `POISSON`, `EXPONDIST`, `CONFIDENCE` |
| Statistical tests | `CHISQ.TEST`, `F.TEST`, `T.TEST`, `Z.TEST`, `CHITEST`, `FTEST`, `TTEST`, `ZTEST` |
| Database | `DSUM`, `DAVERAGE`, `DCOUNT`, `DCOUNTA`, `DGET`, `DMAX`, `DMIN`, `DPRODUCT`, `DSTDEV`, `DSTDEVP`, `DVAR`, `DVARP` |
| Financial | `PV`, `FV`, `FVSCHEDULE`, `PMT`, `NPER`, `RATE`, `NPV`, `IRR`, `IPMT`, `PPMT`, `ISPMT`, `SLN`, `SYD`, `DB`, `DDB`, `VDB`, `EFFECT`, `NOMINAL`, `CUMIPMT`, `CUMPRINC`, `MIRR`, `XNPV`, `XIRR`, `RRI`, `PDURATION`, `DOLLARDE`, `DOLLARFR` |
| Bonds and Treasury bills | `PRICE`, `YIELD`, `DURATION`, `MDURATION`, `ACCRINT`, `ACCRINTM`, `DISC`, `PRICEDISC`, `YIELDDISC`, `PRICEMAT`, `YIELDMAT`, `ODDFPRICE`, `ODDFYIELD`, `ODDLPRICE`, `ODDLYIELD`, `RECEIVED`, `INTRATE`, `COUPPCD`, `COUPNCD`, `COUPNUM`, `COUPDAYBS`, `COUPDAYS`, `COUPDAYSNC`, `TBILLEQ`, `TBILLPRICE`, `TBILLYIELD` |
| Number bases | `DEC2BIN`, `DEC2OCT`, `DEC2HEX`, `BIN2DEC`, `OCT2DEC`, `HEX2DEC`, `BIN2OCT`, `BIN2HEX`, `OCT2BIN`, `OCT2HEX`, `HEX2BIN`, `HEX2OCT`, `BASE`, `DECIMAL`, `ROMAN`, `ARABIC` |
| Engineering | `CONVERT`, `DELTA`, `GESTEP`, `ERF`, `ERF.PRECISE`, `ERFC`, `ERFC.PRECISE`, `GAMMA`, `GAMMALN`, `GAMMALN.PRECISE`, `BESSELI`, `BESSELJ`, `BESSELK`, `BESSELY` |
| Complex numbers | `COMPLEX`, `IMREAL`, `IMAGINARY`, `IMABS`, `IMARGUMENT`, `IMCONJUGATE`, `IMSUM`, `IMSUB`, `IMPRODUCT`, `IMDIV`, `IMPOWER`, `IMSQRT`, `IMEXP`, `IMLN`, `IMLOG10`, `IMLOG2`, `IMSIN`, `IMCOS`, `IMTAN`, `IMSINH`, `IMCOSH`, `IMSEC`, `IMCSC`, `IMCOT`, `IMSECH`, `IMCSCH` |

A result with several values spills into the cells beside it: see [Formulas](guide/formulas.md).

gridcalc also accepts names Excel does not have, such as `AVG` and `LOG2`. Excel gives `#NAME?` for them.

## Not implemented

| Group | Functions |
|---|---|
| Outside data and services | `WEBSERVICE`, `FILTERXML`, `RTD`, `IMAGE`, `STOCKHISTORY`, `TRANSLATE`, `DETECTLANGUAGE`, `COPILOT`, `CALL`, `REGISTER.ID` |
| Cubes and PivotTables | `CUBEKPIMEMBER`, `CUBEMEMBER`, `CUBEMEMBERPROPERTY`, `CUBERANKEDMEMBER`, `CUBESET`, `CUBESETCOUNT`, `CUBEVALUE`, `GETPIVOTDATA` |
| Grouping | `GROUPBY`, `PIVOTBY`, `PERCENTOF` |
| Forecasting | `FORECAST.ETS`, `FORECAST.ETS.CONFINT`, `FORECAST.ETS.SEASONALITY`, `FORECAST.ETS.STAT` |
| Depreciation | `AMORDEGRC`, `AMORLINC` |
| Byte-based and Asian text | `ASC`, `DBCS`, `JIS`, `PHONETIC`, `BAHTTEXT`, `FINDB`, `LEFTB`, `LENB`, `MIDB`, `REPLACEB`, `RIGHTB`, `SEARCHB` |
| Other | `INFO`, `EUROCONVERT` |

The first two groups are out of scope: gridcalc works on local files and has no PivotTables.

## Differences

- `VDB` accepts whole periods only. A fractional start or end gives `#NUM!`.
- `CELL` knows `"address"`, `"col"`, `"row"`, `"contents"` and `"type"`. Others give `#VALUE!`.
- `HYPERLINK` shows its text but opens nothing.

[Limitations](reference/limitations.md) lists the gaps that are not about functions.
