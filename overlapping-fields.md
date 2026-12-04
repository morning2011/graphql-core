# Union 不同成员片段中同名响应字段的冲突判定分析

> 分析对象：本仓库 **graphql-core 3.2.6**（`src/graphql/version.py:7-8` 标注移植自 **graphql-js 16.8.2**）
> 核心代码：[`src/graphql/validation/rules/overlapping_fields_can_be_merged.py`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py)（共 784 行，下称“规则文件”）
> 测试依据：[`tests/validation/test_overlapping_fields_can_be_merged.py`](tests/validation/test_overlapping_fields_can_be_merged.py)（47 个用例，本机全部通过）、[`tests/validation/harness.py`](tests/validation/harness.py)（默认 schema 含 `union CatOrDog = Cat | Dog`）
> 报告日期：2026-12-04。所有“实测”结论均由本仓库源码以 `PYTHONPATH=src` 直接调用 `graphql.validation.validate(..., [OverlappingFieldsCanBeMergedRule])` 复现。

---

## 0. 结论摘要（TL;DR）

针对“**同一响应名（response name，即别名或字段名）出现在 union 不同成员的片段中**”这一场景，通读实际校验代码并运行验证矩阵后，结论如下：

1. **冲突判定的第一道分流是静态父类型是否“互斥”**，而代码中的互斥谓词是一个严格的类型种类判断（规则文件 `532-536` 行）：

   ```python
   are_mutually_exclusive = parent_fields_are_mutually_exclusive or (
       parent_type1 != parent_type2
       and is_object_type(parent_type1)
       and is_object_type(parent_type2)
   )
   ```

   union 的成员在 schema 校验中被强制只能是 Object 类型（[`src/graphql/type/validate.py:422-444`](src/graphql/type/validate.py#L422-L444)，`Union type ... can only include Object types`）。因此 `fragment F on Dog { ... }` 与 `fragment G on Cat { ... }`（或 `... on Dog` / `... on Cat` 内联片段）中同名响应字段的两个父类型分别是 `Dog`、`Cat` 两个**不同 Object 类型** → 互斥成立 → **跳过“字段名必须相同”和“参数必须相同”两项检查**（`542-555` 行）。

2. **返回类型兼容性检查不受互斥豁免**：`do_types_conflict()`（`615-644` 行）在互斥分支之外**无条件执行**（`557-562` 行）。即使两个成员类型绝不重叠，`Int` vs `String`、`String!` vs `String`、`[T]` vs `T`、不同枚举/标量仍会报冲突；两个复合类型则不在此层判冲突，转由嵌套选择集比较。

3. **嵌套选择兼容性递归比较，并把（可能已派生为 True 的）互斥标志向下传播**（`567-580` 行 → `355-434` 行）。深层子冲突经 `subfield_conflicts()`（`731-745` 行）折叠成**一条**挂在外层响应名上的层级化错误，错误节点列表按“外层字段 1 → 深层冲突字段 1 … ‖ 外层字段 2 → 深层冲突字段 2 …”链式拼接。

4. **可接受的查询边界**（本规则口径，已实测 + 仓库测试佐证）：union 两个不同 Object 成员的片段里，同一响应名可以指向**不同字段目标、带不同参数**，只要两侧**返回类型形状兼容**（List/Non-Null 包装结构一致；leaf 命名类型同一；同为复合类型时嵌套选择可合并）。仓库默认全量校验（`specified_rules` 包含本规则，[`specified_rules.py:80`](src/graphql/validation/specified_rules.py#L80)、[`specified_rules.py:128`](src/graphql/validation/specified_rules.py#L128)）对该“安全分歧”查询同样放行（实测 Case C5）。

5. **边界与不可外推之处**：本规则是**纯静态校验**，不执行查询、不接触运行时值或 resolver；代码从不查询 union 成员表，也不做 schema 级 `DoTypesOverlap` 计算。题目所说的“运行时类型互斥”在本实现里只是“两个不同 Object 类型条件”这一静态近似——它对“合法 schema 中的 union 成员”是可靠的（由类型系统不变量保证），但对 interface/union 父类型、未来 schema 扩展、深层交叉片段等情形并不等价于运行时互斥。第 10 节把“源码能支撑”与“源码不能支撑”的结论逐条分开。

---

## 1. 场景与术语

### 1.1 响应名的确定

字段收集时，响应名取别名，无别名则取字段名（规则文件 `707` 行）：

```python
response_name = selection.alias.value if selection.alias else field_name
```

收集结果是 `NodeAndDefCollection = Dict[str, List[NodeAndDef]]`，其中

```python
NodeAndDef = Tuple[GraphQLCompositeType, FieldNode, Optional[GraphQLField]]  # 规则文件 98 行
```

即每个响应名对应一组三元组：**该字段被收集时的静态父类型 + AST 字段节点 + schema 字段定义（可能为 `None`）**。冲突比较只在**同一响应名**的字段之间进行（`449`、`491-492` 行）。

### 1.2 本文使用的标准场景

仓库测试 harness 的 schema（[`tests/validation/harness.py:16-120`](tests/validation/harness.py#L16-L120)）定义了：

```graphql
interface Pet { name(surname: Boolean): String }
type Dog implements Pet & Mammal & Canine {
  name(surname: Boolean): String
  nickname: String
  barkVolume: Int
  ...
}
type Cat implements Pet {
  name(surname: Boolean): String
  nickname: String
  meows: Boolean
  meowVolume: Int
  furColor: FurColor
  ...
}
union CatOrDog = Cat | Dog
type QueryRoot { catOrDog: CatOrDog ... }
```

本文的头条场景（片段形式）：

```graphql
{
  catOrDog {
    ...DogName
    ...CatName
  }
}
fragment DogName on Dog { label: name }
fragment CatName on Cat { label: nickname }
```

以及内联片段等价形式：

```graphql
{
  catOrDog {
    ... on Dog { label: name }
    ... on Cat { label: nickname }
  }
}
```

注意：两个片段的响应名都是 `label`，但真实字段名分别是 `name` 与 `nickname`，返回类型都是 `String`。按题目列举的四个条件，这正是“互斥成员 + 字段/参数可分歧 + 返回类型与嵌套形状需兼容”的典型边界用例。

---

## 2. 判定算法的代码结构与调用链

规则的类文档引用规范章节 `sec-Field-Selection-Merging`（规则文件 `49-55` 行），文件头注释用 A–J 描述了完整比较策略（`103-153` 行）。运行时结构如下：

| 阶段 | 函数 / 位置 | 职责 |
|---|---|---|
| 入口 | `OverlappingFieldsCanBeMergedRule.enter_selection_set` (`69-86`) | 访问器遍历到**每个** SelectionSet 时调用 `find_conflicts_within_selection_set`，把返回的每个 Conflict 上报为一条 `GraphQLError`，节点取 `fields1 + fields2`（`84` 行） |
| A | `collect_conflicts_within` (`437-467`) | 同一 field_map 内、同一响应名的字段两两比较；调用 `find_conflict` 时互斥标志**硬编码 `False`**（`460-461` 行，注释“within one collection is never mutually exclusive”） |
| B | `collect_conflicts_between_fields_and_fragment` (`217-275`) | 外层字段集 vs 某个 spread 片段的字段集（D 直接比较 `245-253`；E 递归到片段内嵌套 spread `257-275`） |
| C | `collect_conflicts_between_fragments` (`278-352`) | 同一选择集内多个 spread 片段两两比较（F 比较两个片段自身字段 `318-326`；G 互相递归对方的嵌套片段 `330-352`） |
| H–J | `find_conflicts_between_sub_selection_sets` (`355-434`) | 两个重叠字段都有选择集时，比较其嵌套选择集（H 两组字段 `381-389`；I 与对方片段交叉 `393-417`；J 片段两两交叉 `422-432`） |
| 核心判定 | `find_conflict` (`509-582`) | 单对字段的全部条件判定，见第 3–6 节 |
| 参数比较 | `same_arguments` (`585-608`) + `stringify_value` (`611-612`) | 规范化后逐参数比较 |
| 类型比较 | `do_types_conflict` (`615-644`) | 包装结构 + leaf 同一性 |
| 冲突折叠 | `subfield_conflicts` (`731-745`) + `reason_message` (`38-45`) | 嵌套冲突上卷为一条层级理由与节点链 |
| 记忆化 | `PairSet` (`748-784`) | 片段对比较去重，键含互斥标志 |
| 字段收集 | `get_fields_and_fragment_names` (`647-668`) / `get_referenced_fields_and_fragment_names` (`671-689`) / `collect_fields_and_fragment_names` (`692-728`) | 展开内联片段、登记 spread、解析字段定义与父类型 |

驱动方式：[`src/graphql/validation/validate.py:80-86`](src/graphql/validation/validate.py#L80-L86) 用 `TypeInfoVisitor(TypeInfo(schema), ParallelVisitor(visitors))` 遍历整份文档；本规则因此既能拿到 schema 类型信息，也会被访问到每个 FragmentDefinition 和每个嵌套 SelectionSet。测试 harness 的 `assert_validation_errors` 只挂载本规则（[`tests/validation/harness.py:123-132`](tests/validation/harness.py#L123-L132)），所以下文单规则实验不受其他规则干扰；全量校验的差异在第 8.4 节说明。

### 2.1 父类型（parent_type）是怎么记录的

这是理解“互斥”判定的关键，因为互斥公式比较的是三元组里的 `parent_type1/2`：

- **普通字段**：使用调用方传入的 `parent_type`。规则入口传入 `self.context.get_parent_type()`（`74` 行），而 `ValidationContext.get_parent_type()` 委托给 `TypeInfo`（[`src/graphql/validation/validation_context.py:231-232`](src/graphql/validation/validation_context.py#L231-L232)）。`TypeInfo.enter_selection_set` 把“当前类型的命名类型（若为复合类型）”压入父类型栈（[`src/graphql/utilities/type_info.py:147-153`](src/graphql/utilities/type_info.py#L147-L153)）；进入字段时把字段返回类型压入类型栈（`type_info.py:155-163`）；进入 operation 时压入根类型（`168-170`）。
- **内联片段 `... on T`**：收集时用 `type_from_ast(schema, type_condition)` 得到 `T`，并以 `T` 为父类型**递归收集同一 map**（规则文件 `715-728` 行）；无类型条件的内联片段沿用外层 `parent_type`（`717-721` 行）。
- **片段定义 `fragment F on T`**：spread 本身只登记名字（`713-714` 行）；片段字段在 `get_referenced_fields_and_fragment_names` 中以 `type_from_ast(context.schema, fragment.type_condition)` 为父类型收集（`686-688` 行）。TypeInfo 侧 `enter_fragment_definition = enter_inline_fragment`（[`type_info.py:185`](src/graphql/utilities/type_info.py#L185)），同样把 `T` 压栈。
- **嵌套子选择集比较**：父类型取两个字段**返回类型的命名类型** `get_named_type(type1)` / `get_named_type(type2)`（规则文件 `575-578`）；`get_named_type(None)` 返回 `None`（[`src/graphql/type/definition.py:1823-1831`](src/graphql/type/definition.py#L1823-L1831)），不会抛错。
- **字段定义解析**：仅当父类型是 Object 或 Interface 时才查 `parent_type.fields`；Union 等类型上 `field_def = None`（规则文件 `702-706`）。

---

## 3. 条件一：类型互斥如何影响冲突判定

### 3.1 代码中的精确谓词

`find_conflict` 的开头（规则文件 `523-536` 行）：

```python
parent_type1, node1, def1 = field1
parent_type2, node2, def2 = field2

# If it is known that two fields could not possibly apply at the same time, due to
# the parent types, then it is safe to permit them to diverge in aliased field or
# arguments used as they will not present any ambiguity by differing. It is known
# that two parent types could never overlap if they are different Object types.
# Interface or Union types might overlap - if not in the current state of the
# schema, then perhaps in some future version, thus may not safely diverge.
are_mutually_exclusive = parent_fields_are_mutually_exclusive or (
    parent_type1 != parent_type2
    and is_object_type(parent_type1)
    and is_object_type(parent_type2)
)
```

随后只有在 **`not are_mutually_exclusive`** 时才做两项检查（`542-555` 行）：

```python
if not are_mutually_exclusive:
    name1 = node1.name.value
    name2 = node2.name.value
    if name1 != name2:
        return ((response_name, f"'{name1}' and '{name2}' are different fields"), [node1], [node2])
    if not same_arguments(node1, node2):
        return (response_name, "they have differing arguments"), [node1], [node2]
```

由此得到本场景的核心映射：

| 比较的两个字段的父类型（静态类型条件） | 谓词结果 | 字段名检查 | 参数检查 |
|---|---|---|---|
| `Dog` vs `Cat`（union `CatOrDog` 的两个不同 Object 成员） | **互斥=True** | 跳过 | 跳过 |
| `Dog` vs `Dog`（同一成员的两个片段/两处选择） | `parent_type1 == parent_type2` → False | 执行，不一致即冲突 | 执行 |
| `Pet`(Interface) vs `Dog`(Object) | 至少一方不是 Object → False | 执行 | 执行 |
| `IntBox`(Object) vs `NonNullStringBox1`(Interface) | False（保守，见 3.4） | 执行 | 执行 |
| `CatOrDog`(Union) 上的直接字段 vs 其他 | 非 Object → False（除非外层传播了 True） | 执行 | 执行 |
| 外层已判定互斥的字段，其嵌套子字段 | `parent_fields_are_mutually_exclusive=True` → **True**（与子字段自身父类型无关） | 跳过 | 跳过 |

**关键点：规则文件全文没有导入 `is_union_type`，也没有任何对 `schema.get_type("CatOrDog").types` 之类 union 成员表的查询**（对文件 grep `union` 仅命中 typing 导入、`Union[...]` 类型注解和 `530` 行注释）。也就是说，代码并不知道 `Dog`/`Cat` 是某个 union 的成员；它只利用“两个不同的 Object 类型”这一通用事实。union 场景恰好满足该事实，所以结论成立——但这是类型种类谓词的**推论**，不是 union 专项逻辑。

### 3.2 实测证据：互斥豁免名称与参数

以下实验均用本仓库源码执行（schema 见附录 A），只挂载本规则：

**Case A1 — 不同成员片段、同响应名、不同目标字段、返回同为 String：合法。**

```graphql
{ pet { ...DogName ...CatName } }
fragment DogName on Dog { label: name }
fragment CatName on Cat { label: nickname }
```

```
RESULT: VALID (overlap rule only)
```

使用 harness 自带的 `CatOrDog` schema、把 `pet` 换成 `catOrDog` 并改用 harness 的 `Dog/Cat`（`Dog.name: String`、`Cat.nickname: String`）结果相同（Case A1/A6）。

**Case A2 — 不同成员片段、同一真实字段名 `name`、参数不同：合法。**

```graphql
fragment DogArgs on Dog { label: name(surname: true) }
fragment CatArgs on Cat { label: name }
```

```
RESULT: VALID (overlap rule only)
```

这与仓库已有测试 `allows_different_args_where_no_conflict_is_possible`（[`test_overlapping_fields_can_be_merged.py:216-230`](tests/validation/test_overlapping_fields_can_be_merged.py#L216-L230)，`Pet { ... on Dog { name(surname: true) } ... on Cat { name } }` 断言合法）是同一代码路径，只是把内联片段换成了挂在 union 上的独立片段。

**Case C5 — A1+A2 组合（不同目标字段 + 不同参数），运行完整默认校验器：仍然合法。**

```
RESULT: VALID (full default rules)
```

即默认 `specified_rules` 全套规则（含 `PossibleFragmentSpreads`、`FieldsOnCorrectType` 等）都接受该查询：片段类型条件 `Dog`/`Cat` 都是 `CatOrDog` 的合法成员。

### 3.3 互斥标志沿嵌套递归传播，且受 PairSet 记忆化约束

`find_conflict` 算出的 `are_mutually_exclusive` 被原样传入子选择集比较（规则文件 `570-579`）：

```python
conflicts = find_conflicts_between_sub_selection_sets(
    context, cached_fields_and_fragment_names, compared_fragment_pairs,
    are_mutually_exclusive,            # ← 派生后的互斥标志向下传播
    get_named_type(type1), selection_set1,
    get_named_type(type2), selection_set2,
)
```

在 `find_conflicts_between_sub_selection_sets` 内，该标志又传给 H/I/J 所有比较（`386`、`399`、`414`、`429` 行），最终在更深层的 `find_conflict` 中与局部派生值做 OR（`532` 行）。因此“外层两个字段父类型互斥”会让**其嵌套选择集之间的所有跨侧字段对**都获得名称/参数豁免，即使这些子字段记录的父类型是接口或相同对象类型。

片段对的递归比较由 `PairSet` 记忆化（`748-784` 行），键是排序后的片段名对 + 布尔标志。其 `has()` 有专门的非对称语义（`771-774` 行注释）：

```python
# are_mutually_exclusive being False is a superset of being True,
# hence if we want to know if this PairSet "has" these two with no exclusivity,
# we have to ensure it was added as such.
return True if are_mutually_exclusive else are_mutually_exclusive == result
```

即：以 `True` 查询时，该片段对只要比较过（无论当时标志）就视为已处理；以 `False` 查询时，只有当初以 `False` 记录过才跳过。这保证“先以互斥上下文比较、后以非互斥上下文比较”不会漏掉更严格的检查。仓库测试 `reports_each_conflict_once`（`304-352` 行）验证同一对片段在 `f1`/`f2`/`f3` 多个选择集中只产生去重后的三条不同冲突；`reports_correctly_when_a_non_exclusive_follows_an_exclusive`（`725-783` 行）专门覆盖记忆化顺序。

**传播机制的实际边界（实测 Case D）**：构造外层 `A`/`B` 两个不同 union 成员（互斥），各自的 `pet: Pet` 子选择集里又用 `... on Dog` / `... on Cat` 内联片段；两侧在**同一个具体父类型 `Dog`** 上的同名 `x` 字段参数不同（`name(surname: true)` vs `name(surname: false)`）：

```graphql
{ u {
  ... on A { p: pet { ... on Dog { x: name(surname: true) }  ... on Cat { x: name } } }
  ... on B { p: pet { ... on Dog { x: name(surname: false) } ... on Cat { x: name } } }
} }
```

```
OVERLAP RULE: VALID
full-default errors: 0
```

原因正是外层 `A vs B` 的互斥标志传播到嵌套的跨集合比较，使 `Dog vs Dog` 这一对的参数分歧也被豁免（而每个 `pet` 选择集自身的 within 比较只涉及 `Dog vs Cat`，本就互斥）。这说明本实现的“可接受边界”在深层交叉结构中比“逐对按各自父类型判定”更宽。该行为是 graphql-js 16.8.2 一脉算法的固有设计，仓库测试未直接覆盖此极端排布；第 10.2 节讨论它与最新 spec draft 文本的差异。

### 3.4 不被视为互斥的组合（实测反例）

- **Case B2 — 同一成员上的两个片段**：

  ```graphql
  fragment DogA on Dog { label: name }
  fragment DogB on Dog { label: nickname }
  ```

  ```
  ERROR: Fields 'label' conflict because 'name' and 'nickname' are different fields.
  locations: [(8, 24), (9, 24)]
  ```

  父类型相同，谓词为 False，名称检查生效。仓库中 `encounters_conflict_in_fragments`（`279-302` 行，两个 `on Type` 片段 `x: a` / `x: b`）同构。

- **Case B1 — 接口片段 vs 其实现类成员片段**（harness schema，`Pet` 由 `Dog`/`Cat` 实现）：

  ```graphql
  { catOrDog { ...PetFrag ...DogFrag } }
  fragment PetFrag on Pet { label: name(surname: true) }
  fragment DogFrag on Dog { label: nickname }
  ```

  ```
  ERROR: Fields 'label' conflict because 'name' and 'nickname' are different fields.
  locations: [(8, 27), (9, 27)]
  ```

  `Pet` 与 `Dog` 在运行时确实可能同时作用于同一个 Dog 实例（二者有重叠），代码不豁免在语义上是正确的；但代码做出这个判断的依据仅仅是“一方不是 Object 类型”，**没有**计算接口的实现类型集合。

- **仓库既有测试 `conflicting_return_types_which_potentially_overlap`**（`645-673` 行）更直白地说明了保守策略：`... on IntBox { scalar }`（`Int`）与 `... on NonNullStringBox1 { scalar }`（`String!`）中，父类型是 Object vs Interface，当前 schema 里 `IntBox` 并不实现 `NonNullStringBox1`（`NonNullStringBox1Impl` 才同时实现），但测试注释明确写道：“an object could potentially be both the Object type IntBox and the interface type NonNullStringBox1. While that condition does not exist in the current schema, the schema could expand in the future to allow this.”——所以代码不把它当互斥，名称/参数照常检查，随后由返回类型检查报出 `'Int' and 'String!'` 冲突。

- **Union 类型条件上的直接字段（防御性边界）**：

  ```graphql
  fragment OnUnionA on CatOrDog { label: someFieldA }
  fragment OnUnionB on CatOrDog { label: someFieldB }
  ```

  单规则运行报 `'someFieldA' and 'someFieldB' are different fields`（位置 `(8,33),(9,33)`）；全量校验额外报两条 `Cannot query field 'someFieldA'/'someFieldB' on type 'CatOrDog'`（来自 `FieldsOnCorrectType`）。此情形下字段定义为 `None`，返回类型检查被 `if type1 and type2 and ...`（`557` 行）跳过，但名称检查仍因父类型是 Union（非 Object）而执行。正常的 union 查询不会在 union 类型条件上直接放字段（GraphQL union 不能声明字段），该边界仅用于说明代码的容错路径。

---

## 4. 条件二：返回类型兼容性（互斥也不豁免）

### 4.1 判定逻辑

`find_conflict` 在名称/参数检查之后，**无论是否互斥**都执行（规则文件 `538-562` 行）：

```python
type1 = cast(Optional[GraphQLOutputType], def1 and def1.type)
type2 = cast(Optional[GraphQLOutputType], def2 and def2.type)

if type1 and type2 and do_types_conflict(type1, type2):
    return ((response_name, f"they return conflicting types '{type1}' and '{type2}'"),
            [node1], [node2])
```

`do_types_conflict`（`615-644` 行）的规则与规范的 `SameResponseShape` 同构：

1. **List 包装**：一侧是 List 而另一侧不是 → 冲突；两侧都是 List → 递归比较 `of_type`（`622-629` 行）。
2. **Non-Null 包装**：一侧是 `!` 而另一侧不是 → 冲突；两侧都是 Non-Null → 递归比较内层（`632-641` 行）。
3. **leaf 类型**（Scalar 或 Enum，`is_leaf_type`）：只要有一侧是 leaf，就要求 **类型对象同一性** `type1 is not type2` 为假，即两个命名 leaf 必须是同一个类型实例（`642-643` 行）。注意这里是 Python 对象身份比较；同一 schema 内同名字段解析到的是同一类型对象（内置 `String` 等更是全局单例），所以等价于“命名类型相同”。
4. **两个都是复合类型**（Object/Interface/Union）：本层返回 `False`（不冲突），其字段形状交由第 6 节的嵌套选择比较递归判定——这正是注释“Composite types are ignored as their individual field types will be compared later recursively”（`620-621` 行）的含义。

### 4.2 实测与仓库测试

**Case A3 — 互斥成员但 leaf 类型不同 → 冲突：**

```graphql
fragment DogType on Dog { v: barkVolume }   # Int
fragment CatType on Cat { v: furColor }     # FurColor (enum)
```

```
ERROR: Fields 'v' conflict because they return conflicting types 'Int' and 'FurColor'.
locations: [(8, 27), (9, 27)]
nodes: [FieldNode(name='barkVolume'), FieldNode(name='furColor')]
```

这直接证明：**互斥只豁免名称与参数，不豁免返回类型形状**。仓库中同结论的测试包括：

- `disallows_differing_return_types_despite_no_overlap`（`699-723` 行）：`IntBox.scalar: Int` vs `StringBox.scalar: String`，尽管两个父类型是不同 Object（按本代码谓词已互斥），仍报 `conflicting types 'Int' and 'String'`——测试名本身就点明“despite no overlap”。
- `disallows_differing_return_type_nullability_despite_no_overlap`（`785-809` 行）：`String!` vs `String` 报错。
- `disallows_differing_return_type_list_despite_no_overlap_1`（`811-868` 行）：`[StringBox]` vs `StringBox` 两个方向都报错。
- `conflicting_return_types_which_potentially_overlap`（`645-673` 行）：`Int` vs `String!`。
- 反面对照 `same_wrapped_scalar_return_types`（`950-965` 行）：两个不同接口实现上的 `scalar: String!` 形状一致 → 合法；`compatible_return_shapes_on_different_return_types`（`675-697` 行）：`SomeBox.deepBox: SomeBox` vs `StringBox.deepBox: StringBox`，命名复合类型不同但子选择都只取 `unrelatedField: String` → 合法。

**Case C6 — 复合 vs leaf 混用（只有一侧有选择集）→ 类型检查拦截，不进入嵌套递归：**

```graphql
fragment DogNest on Dog { k: mother { name } }  # mother: Dog（复合，有选择集）
fragment CatNest on Cat { k: nickname }         # nickname: String（leaf，无选择集）
```

```
ERROR: Fields 'k' conflict because they return conflicting types 'Dog' and 'String'.
locations: [(3, 27), (4, 27)]
```

此时互斥使真实字段名 `mother`/`nickname` 的分歧被跳过，但 `do_types_conflict(Dog, String)` 因 `String` 是 leaf 且类型不同而返回 True；又因两个节点并非都有 selection set（`569` 行条件不满足），不会做嵌套比较。

---

## 5. 条件三：参数兼容性

### 5.1 比较方式

参数检查仅在非互斥路径执行（`554` 行），实现为 `same_arguments`（`585-608` 行）：

- 两侧参数列表都为空 → 相等；一侧空一侧非空 → 不等（`591-595` 行）；
- 参数个数不同 → 不等（`597-598` 行）；
- 以第二侧参数名建字典，对第一侧每个参数按名查找（`600-604` 行）；**参数顺序无关**；
- 值比较为 `stringify_value(value1) != stringify_value(value2)`，而 `stringify_value` 是 `print_ast(sort_value_node(value))`（`611-612` 行）。

`sort_value_node`（[`src/graphql/utilities/sort_value_node.py:10-23`](src/graphql/utilities/sort_value_node.py#L10-L23)）只对 **ObjectValue 的字段按名称自然排序**（递归），对 ListValue 只递归排序元素、**保留列表顺序**；随后 `print_ast` 生成规范化文本。因此：

- 参数书写顺序不同 → 等价（仓库测试 `allows_different_order_of_args`，`232-251` 行）；
- Input Object 内字段顺序不同 → 等价（`allows_different_order_of_input_object_fields_in_arg_values`，`253-277` 行）；
- 列表字面量顺序不同 → **不等**（排序不碰列表顺序）；
- 变量按 AST 文本比较：`$a` 与 `$b` 不同，`$a` 与 `$a` 相同；代码不做变量类型、默认值或运行期取值分析。

### 5.2 实测

- **Case C2（非互斥，参数字面量不同）**：两个 `on Pet` 片段（父类型相同 Interface）`k: name(surname: true)` vs `k: name(surname: false)` →

  ```
  ERROR: Fields 'k' conflict because they have differing arguments.
  locations: [(3, 22), (4, 22)]
  ```

- **Case C3a（变量名不同）**：`name(surname: $a)` vs `name(surname: $b)` → 同样 `they have differing arguments`；**Case C3b** 两侧都用 `$a` → VALID。这与现行 spec draft 给出的反例 `conflictingArgsValueAndVar`（字面量 vs 变量）、`conflictingArgsWithVars`（`$varOne` vs `$varTwo`）的判定方向一致（spec 文本为外部对照，见第 10.2 节）。
- **互斥场景下参数检查整体跳过**：Case A2/C5 已验证，`Dog.name(surname: true)` 与 `Cat.name`（无参）可共存。
- 仓库参数冲突测试矩阵：参数缺失/新增（`140-176` 行）、枚举值不同（`178-195` 行）、参数名不同（`197-214` 行）均报 `they have differing arguments`，错误节点是两个 FieldNode。
- **指令不参与本规则判定**：`find_conflict` 完全不读取 `node.directives`。实测 Case C4：互斥成员上 `k: name @include(if: true)` 与 `k: name @include(if: false)` → VALID；仓库测试 `different_skip_or_include_directives_accepted`（`74-85` 行）明确注释“Differing skip/include directives don't create an ambiguous return value”。`@include`/`@skip` 的正确性由其他规则（如 `KnownDirectives`、`ValuesOfCorrectType`）和执行期处理。

---

## 6. 条件四：嵌套选择兼容性与冲突上卷

### 6.1 递归条件与比较内容

只有当两个字段节点**都**带有 selection set 时才递归（规则文件 `567-580` 行）：

```python
selection_set1 = node1.selection_set
selection_set2 = node2.selection_set
if selection_set1 and selection_set2:
    conflicts = find_conflicts_between_sub_selection_sets(
        ..., are_mutually_exclusive,
        get_named_type(type1), selection_set1,
        get_named_type(type2), selection_set2,
    )
    return subfield_conflicts(conflicts, response_name, node1, node2)
return None
```

递归内部对两个子选择集做 H/I/J 三组比较（第 2 节表），其判定仍回到同一个 `find_conflict`，所以第 3–5 节的全部条件（互斥派生/传播、名称、参数、`do_types_conflict`）在每一层重复适用。

### 6.2 嵌套冲突如何折叠成一条错误

`subfield_conflicts`（`731-745` 行）把递归得到的多个子冲突合并为**一个** Conflict：

```python
if conflicts:
    return (
        (response_name, [conflict[0] for conflict in conflicts]),
        list(chain([node1], *[conflict[1] for conflict in conflicts])),
        list(chain([node2], *[conflict[2] for conflict in conflicts])),
    )
```

即：理由变成 `(外层响应名, [子冲突理由, ...])` 的递归结构；错误节点列表把**外层两个字段节点前置**，再按子冲突顺序追加各自的深层节点。消息文案由 `reason_message`（`38-45` 行）递归生成：列表理由渲染为 `subfields 'x' conflict because ...`，多个子冲突用 ` and ` 连接。

### 6.3 实测 Case A4（union 成员片段 + 嵌套 leaf 类型冲突）

```graphql
fragment DogNest on Dog { k: child { v } }   # DogChild.v: Int
fragment CatNest on Cat { k: child { v } }   # CatChild.v: String
```

```
ERROR: Fields 'k' conflict because subfields 'v' conflict because
       they return conflicting types 'Int' and 'String'. Use different aliases ...
locations: [(8, 27), (8, 38), (9, 27), (9, 38)]
nodes: [FieldNode(name='child' alias='k'), FieldNode(name='v'),
        FieldNode(name='child' alias='k'), FieldNode(name='v')]
```

要点：

- 最外层 `k`（真实字段 `child`）的父类型 `Dog`/`Cat` 互斥，所以外层字段名同为 `child`、参数相同与否都不关键；外层返回类型 `DogChild`/`CatChild` 都是复合类型，`do_types_conflict` 放行；
- 递归到 `v` 时，两侧 leaf 类型 `Int`/`String` 冲突，生成子冲突；
- 最终错误**上卷到最近的、发起递归的公共响应名 `k`**，而不是只报内层 `v`；
- `locations` 顺序与节点链一一对应：`[k@Dog行列27, v@DogChild行列38, k@Cat行列27, v@CatChild行列38]`。

对照 **Case A5（不同复合返回类型但嵌套形状兼容）→ VALID**：

```graphql
fragment DogShape on Dog { k: friend { id } }   # Dog.friend: Dog; Dog.id: ID
fragment CatShape on Cat { k: friend { id } }   # Cat.friend: Cat; Cat.id: ID
```

`Dog` vs `Cat` 复合类型在 `do_types_conflict` 不冲突；递归比较 `id` 时两侧都是 `ID` 单例且无选择集 → 无冲突。这说明“返回类型兼容”对复合类型的实际含义是**递归到 leaf 的形状/字段可合并**，而非命名返回类型相等。

仓库中同类层级证据：`deep_conflict`（`354-376` 行，两层、4 个位置）、`deep_conflict_with_multiple_issues`（`378-405` 行，两个子冲突用 `and` 连接、6 个位置）、`very_deep_conflict`（`407-442` 行，三层理由链）、`reports_deep_conflict_to_nearest_common_ancestor`（`444-473` 行，冲突被报到内层 `deepField` 而非最外层 `field`——因为该对比较本身发生在 `deepField` 这一层）、`reports_deep_conflict_in_nested_fragments`（`475-512` 行）、`reports_deep_conflict_in_nested_fragments`（`514-560` 行，跨四层片段的 `x`/`y` 双冲突）、`disallows_differing_deep_return_types_despite_no_overlap`（`901-931` 行，`box` 下 `scalar` 的 `String` vs `Int` 被上卷为 `Fields 'box' ... subfields 'scalar' ...`）、`compares_deep_types_including_list`（`980-1022` 行，含 List/嵌套片段的三层链）。

---

## 7. 冲突判定总表（Union 成员片段场景）

设同一响应名 R 下比较字段 F1（静态父类型 P1、返回类型 T1、AST 节点 N1、定义 D1）与 F2（P2/T2/N2/D2）：

| # | 父类型关系（代码可见信息） | `are_mutually_exclusive` | 真实字段名 `node.name` | 参数 `same_arguments` | 返回类型 `do_types_conflict` | 嵌套选择 | 典型结论 |
|---|---|---|---|---|---|---|---|
| 1 | `Dog` vs `Cat`：union 两个不同 Object 成员 | **True**（公式直接派生） | 不检查 | 不检查 | **始终检查**：包装须同构；leaf 须同类型 | 都有选择集则递归，标志=True 下传 | 目标字段/参数可不同；类型形状与嵌套须兼容。A1/A2/A5/C5 合法；A3/A4/C6 报错 |
| 2 | `Dog` vs `Dog`：同一成员的两个片段/选择 | False（相等） | 必须相同，否则 `'a' and 'b' are different fields` | 必须规范化相等 | 始终检查 | 递归，标志=False | 标准冲突，B2 / `encounters_conflict_in_fragments` |
| 3 | `Pet`(Interface) vs `Dog`(Object) | False（一方非 Object） | 强制 | 强制 | 始终检查 | 递归 | B1 报字段名冲突；语义上二者实例集合确有重叠 |
| 4 | `IntBox`(Object) vs `NonNullStringBox1`(Interface) | False（保守，防未来 schema 扩展） | 强制 | 强制 | 报 `Int` vs `String!` | 视选择集 | 仓库 `645-673` 行用例 |
| 5 | 两个 Interface / Interface vs Union / Union 上直接字段 | False | 强制 | 强制 | 有 def 时检查；def=None 时跳过 | 以 named 返回类型为父递归（可能为 None） | 由本规则 + 其他规则分别报告 |
| 6 | 行 1 的外层互斥向深层传播，遇到任意子父类型对 | **True**（参数 `parent_fields_are_mutually_exclusive` OR 派生） | 不检查 | 不检查 | 始终检查 | 继续传播 | D 探针：深层跨侧同具体父类型的参数分歧也被放行（本实现实际边界） |
| 7 | 任意一对，两侧都有选择集且子比较有冲突 | — | 同上 | 同上 | 同上 | 子冲突折叠上卷 | 错误挂在当前层响应名，节点链含全部层级节点（A4） |
| 8 | 任意一对，仅一侧有选择集 | — | 同上 | 同上 | 类型检查仍可能拦截（C6） | 不递归 | 复合 vs leaf 等形状冲突直接报在 R |

补充：

- 比较是**笛卡尔配对**：同一响应名的 field_map 列表可能含多个字段（内联片段 + 多片段展开），`collect_conflicts_within` 与 `collect_conflicts_between` 对每一对都调用 `find_conflict`，每个非空 Conflict 独立上报（`454-467`、`494-506` 行）。
- 未知片段名直接 `return` 忽略（`231-233`、`303-306` 行），不会因本规则报错；片段是否存在由 `KnownFragmentNames` 等规则负责（仓库测试 `ignores_unknown_fragments`，`562-576` 行）。
- 递归片段有循环保护：除 PairSet 记忆化外，`collect_conflicts_between_fragments` 对同名片段自比较直接返回（`293-294` 行），并有 `does_not_infinite_loop_on_*` 四个测试（`1089-1158` 行）。

---

## 8. 错误节点、位置与报告形态

### 8.1 一条错误的构成

`enter_selection_set`（`77-86` 行）对每个 Conflict 构造：

```python
GraphQLError(
    f"Fields '{reason_name}' conflict because {reason_msg}."
    " Use different aliases on the fields to fetch both"
    " if this was intentional.",
    fields1 + fields2,
)
```

- `reason_name` 是**响应名**（alias 优先），所以消息开头永远是 `Fields '<response name>' conflict`；“不同字段”理由里出现的是两个**真实字段名** `node.name.value`（`548` 行）。
- 错误节点就是 Conflict 元组里的两个 `List[FieldNode]`：浅层冲突各含 1 个节点；嵌套折叠后由 `subfield_conflicts` 拼成多层链（见 6.2）。
- `GraphQLError` 的 `locations` 由 nodes 的 loc 派生。FieldNode 的 loc 起点是该字段的**第一个 token**：有别名时是别名 token，无别名时是字段名 token。实测列号与仓库断言均印证这一点，例如仓库 `sameAliasesWithDifferentFieldTargets`（`87-105` 行）中 `fido: name` / `fido: nickname` 的断言位置 `(3, 15)`、`(4, 15)` 正是别名 `fido` 的列。
- 本规则构造错误时**不设置 `path`**，因此错误对象 `path` 为 `None`；仓库 harness 以 dict 等价比较，多个用例显式断言 `"path": None`（如 `102`、`402`、`439` 行）。

### 8.2 错误在哪个访问点产生、节点指向哪里

- 规则对文档中**每个** SelectionSet 都执行一次 `find_conflicts_within_selection_set`。对于“外层选择集只含 spread、冲突在两个片段之间”的结构（本文片段式头条），冲突由**包含 spread 的那个外层 SelectionSet 访问**触发（算法 C），但错误节点是片段定义内部的 FieldNode，因此位置落在 `fragment ...` 行内（Case A4 的位置在第 8/9 行的片段声明上，而非查询体的 spread 行）。
- 对于内联片段形式，字段在收集时被透明并入外层 map，冲突由外层选择集的 within 比较触发，位置直接指在内联字段上（Case B3 全量校验输出 `(4,18),(5,18)`）。
- 同一逻辑冲突可能被多个选择集的比较路径触及，但 `PairSet` 记忆化会抑制片段对的重复递归比较；`reports_each_conflict_once` 证明跨 `f1/f2/f3` 的报告集合恰好是三对不同字段关系，而非按访问次数重复。规则实例在每次 `validate()` 中新建（[`validate.py:82`](src/graphql/validation/validate.py#L82) `visitors = [rule(context) for rule in rules]`），记忆化不跨校验运行。

### 8.3 消息文案模式（源码 `reason_message` + 各 return 点）

| 触发条件 | 理由字符串（源码字面量） | 示例（实测/测试） |
|---|---|---|
| 非互斥且真实字段名不同 | `'<n1>' and '<n2>' are different fields` (`548`) | `Fields 'label' conflict because 'name' and 'nickname' are different fields.` |
| 非互斥且参数不规范相等 | `they have differing arguments` (`555`) | Case C2 |
| 返回类型冲突 | `they return conflicting types '<t1>' and '<t2>'` (`559`) | `... 'Int' and 'FurColor'` |
| 嵌套子冲突 | 递归列表 → `subfields '<rn>' conflict because <sub>`，多个以 ` and ` 连接 (`38-45`) | A4 的两层文案；`deep_conflict_with_multiple_issues` 的双 `subfields` |

### 8.4 与全量校验的关系

测试 harness 默认只运行本规则（`assert_errors = partial(assert_validation_errors, OverlappingFieldsCanBeMergedRule)`，测试文件 `8` 行）。生产路径 `validate(schema, doc)` 使用 `specified_rules` 元组，本规则在列（`specified_rules.py:128`，导入与规范章节注释在 `80` 行）。全量校验时：

- 本文所有“合法”用例（A1/A2/A5/C5/D-args）在默认规则下均为 0 错误（C5、D-args 已实测）；
- 非法用例可能同时产出其他规则的错误，例如 Case B3 的全量运行只额外确认了 overlap 错误（查询字段在正确的 union 成员类型上，无其他错误）；而 3.4 的 union 直接字段实验中，全量校验多出两条 `FieldsOnCorrectType` 错误。各规则独立上报、互不短路，因此分析“字段合并冲突”时应以本规则的消息/节点为准。

---

## 9. 可接受的查询边界（操作清单）

以下边界均可由本仓库源码路径 + 仓库测试 + 第 3–6 节实测矩阵支撑：

### 9.1 本规则判定为合法的 union 成员片段写法

1. **不同 Object 成员上的片段/内联片段，用同一响应名取不同字段**，例如 `... on Dog { label: nickname }` 与 `... on Cat { label: name }`——父类型 `Dog ≠ Cat` 且均为 Object，名称分歧被豁免（A1/A6；仓库测试 `same_aliases_allowed_on_non_overlapping_fields`，`107-119` 行，虽然其 schema 载体是 `Pet` 接口下的 Dog/Cat 内联片段，但收集到的父类型同样是 Dog/Cat）。
2. **同一响应名下参数不同**（含一侧有参一侧无参、参数值不同、参数名对应不同定义）——互斥时参数检查整体跳过（A2/C5；仓库测试 `216-230` 行）。注意 spec Example 132 的 `safeDifferingArgs` 甚至让 Dog/Cat 两侧调用**不同参数名**的字段（`doesKnowCommand(dogCommand: SIT)` vs `doesKnowCommand(catCommand: JUMP)`）；在本代码中这同样因互斥而不会进入 `same_arguments`。
3. **返回类型形状兼容**：
   - leaf：两个命名类型是同一类型实例（如都是 `String`、都是 `ID`、同一枚举）；`String!` 对 `String!`、`[T]` 对 `[T]` 等包装完全一致；
   - 复合：命名类型可以不同（`Dog` vs `Cat`、`SomeBox` vs `StringBox`），只要两侧都有选择集且递归比较无冲突——即子选择中同响应名字段的名称/参数（在继承互斥标志后）与 leaf 形状兼容（A5；仓库测试 `compatible_return_shapes_on_different_return_types`、`allows_non_conflicting_overlapping_types`，`933-948` 行）。
4. **参数书写规范化等价**：参数顺序、Input Object 字段顺序任意（`sort_value_node` 排序 + 按名匹配）；同一变量在两侧同名引用等价（C3b；仓库测试 `232-277` 行）。
5. **指令差异**（尤其 `@include(if: true/false)`）不影响本规则（`74-85` 行测试、Case C4）。
6. 同一字段、同一参数的重复选择（`identical_fields` 等，`24-52` 行）以及递归片段不导致误报或死循环（`1089-1158` 行）。

### 9.2 即使成员互斥仍会被本规则拒绝

1. **leaf 返回类型不一致**：标量之间（`Int` vs `String`）、标量 vs 枚举（A3 的 `Int` vs `FurColor`）、不同枚举/标量；
2. **包装结构不一致**：Nullability 差异（`String!` vs `String`）、List 差异（`[T]` vs `T` 或 `[T]` vs `[T!]` 之类递归差异）；
3. **复合 vs leaf 混用**（C6 的 `Dog` vs `String`）；
4. **嵌套层的形状冲突**：任一递归层级出现上述类型冲突，或在非豁免路径出现名称/参数冲突——错误上卷到最近的公共响应名（A4；测试 `901-931`、`980-1022` 行）；
5. 因此“用别名绕开同名”并不能掩盖返回形状不兼容：别名只改变响应名键，不改变 `find_conflict` 对两个字段定义返回类型的检查。

### 9.3 不满足互斥前提时的严格边界

1. 同一成员类型上的两个同响应名字段必须指向**同一真实字段**且参数规范化相等（B2、C2、`87-214` 行一批测试）；
2. 比较双方父类型涉及 Interface/Union（如 `fragment F on Pet` 与 `fragment G on Dog`，或两个 `on Pet` 片段）时，名称与参数强制一致——代码不做“该接口是否只被这两个 union 成员实现”的 overlap 分析（B1、`645-673` 行）；
3. 深层嵌套中若外层不互斥，互斥标志不会凭空产生；但如 3.3 节 D 探针所示，**外层互斥会向下传播**，使深层配对获得比“逐对看父类型”更宽的豁免——构造复杂嵌套查询时应以本代码的实际递归为准（可直接用第 11 节脚本复现）。

### 9.4 给查询作者的实用判据

对于“union 不同成员片段中同一响应名”的查询，手工判断顺序可直接对应代码：

1. 确认两个同响应名字段各自的**类型条件**是两个不同的 Object 类型（union 成员天然满足；若片段挂在 union/接口上则不满足）；
2. 若满足，名称与参数可以不同——但仍需逐侧核对**返回类型形状**：unwrap 掉 List/Non-Null 后，要么落到同一 leaf 类型，要么两侧都是复合且递归核对子选择；
3. 冲突报错时看消息中的层级链与 locations：最外层 `Fields 'R' conflict` 是上卷点，locations 链指出从哪个外层字段到哪个深层字段出了问题；按消息建议“Use different aliases on the fields to fetch both if this was intentional”改用不同别名是源码给出的标准修复方向（但注意：若冲突来自返回类型形状，改别名只是让两个响应名不再被比较，从而避开本规则——是否符合业务取数意图需自行判断）。

---

## 10. 源码能支撑的结论 vs 不能支撑的部分

### 10.1 本仓库源码 + 仓库测试 + 本次实测可以支撑的结论

| 结论 | 证据 |
|---|---|
| 冲突判定的完整步骤、顺序与短路点（名称 → 参数 → 返回类型 → 嵌套递归） | 规则文件 `find_conflict` `509-582` 行；第 2 节调用链 |
| 互斥谓词的确切公式：`parent_fields_are_mutually_exclusive or (P1≠P2 and is_object(P1) and is_object(P2))` | 规则文件 `532-536` 行 |
| 代码不查询 union 成员关系、不使用 `is_union_type`；union 场景通过“两个不同 Object”间接获得互斥 | 全文件 grep；导入清单 `15-28` 行 |
| union 成员在 schema 层必须是 Object 类型 | [`type/validate.py:422-444`](src/graphql/type/validate.py#L422-L444)；`GraphQLUnionType.types` 类型标注为 `Tuple[GraphQLObjectType, ...]`（[`type/definition.py:1012`](src/graphql/type/definition.py#L1012)、`1041` 行） |
| 互斥只豁免字段名与参数检查；返回类型检查无条件执行；嵌套递归继承互斥标志 | `542-580`、`615-644` 行；实测 A3/A4/C6/D；测试 `699-931` 行 |
| 参数比较的规范化规则（顺序无关、input 字段排序、列表顺序敏感、变量按文本） | `585-612` 行 + [`sort_value_node.py`](src/graphql/utilities/sort_value_node.py)；测试 `232-277` 行；实测 C3 |
| 错误消息模板、理由层级文案、节点链拼接顺序、locations 来源、`path=None` | `38-45`、`77-86`、`731-745` 行；测试中的 locations/path 断言；本次实测输出 |
| 片段对记忆化与去重语义、循环片段安全、未知片段忽略 | `PairSet` `748-784`；`217-352` 行；测试 `304-352`、`562-576`、`1089-1178` 行（本机运行该文件 **47 passed**） |
| 本规则属于默认校验规则集，且与其他规则并行独立上报 | [`specified_rules.py:80,128`](src/graphql/validation/specified_rules.py#L128)；[`validate.py:80-86`](src/graphql/validation/validate.py#L80-L86)；实测全量校验 |
| 第 3–6、9 节列出的全部具体查询在**本仓库代码**下的接受/拒绝结果 | 附录 A 的可复现实验（Python 3.12 + 本仓库 `src/`） |
| 代码移植版本锚点为 graphql-js 16.8.2 | [`src/graphql/version.py:7-8`](src/graphql/version.py#L7-L8) |

### 10.2 源码不能支撑、或超出本仓库范围的结论

1. **“运行时类型是否互斥”的运行时事实无法由本规则证明。** 本规则只处理 AST 与 schema 元数据，不执行查询、不调用 resolver、不读取任何数据。代码中的互斥是**静态类型条件**的近似：它对“合法 schema 中两个不同 Object 类型条件”给出的判断，依赖 GraphQL 类型系统关于“一个对象值只有一个具体 Object 类型、不同 Object 类型互不相交”的不变量（该不变量在本仓库 type 校验代码中有体现）以及 schema 本身通过校验。对于 union 成员片段这一题目场景，该近似是可靠的；但代码没有、也不可能在这个规则里回答“某次实际请求中某个 union 值的动态类型是什么、两个字段是否真的会对同一对象求值”。执行期的字段收集/合并属于 [`src/graphql/execution/`](src/graphql/execution/) 模块，本报告未对其代码做分析，不能把校验通过等同于执行期合并行为的完整证明。

2. **不能据此声称本实现与最新 spec draft 的形式化算法完全一致。** 报告撰写时（2026-12-04）通过网络获取了 `https://spec.graphql.org/draft/` 的 5.3.2 “Field Selection Merging” 文本作为外部对照（临时文件已删除，未改动仓库）。该 draft 的形式化算法已重构为 `FieldsInSetCanMerge(mergedSet)` + `SameResponseShape`（复合类型递归检查合并子选择的形状）的 merged-set 写法，其名称/参数闸门表述为“**If the parent types of fieldA and fieldB are equal or if either is not an Object Type**：必须同名、参数集相同”。对**直接字段对**而言，这一强制条件与本代码的豁免谓词恰为逻辑否定（德摩根律），二者在第 3–6 节的主场景上给出相同决定；draft 的 Example 132/133 也正是 `Pet` 下 `Dog/Cat` 的 `safeDifferingFields`/`safeDifferingArgs` 与 `conflictingDifferingResponses`（leaf 类型 `String` vs `Int`），与本代码 A1/A2/A3 的判定方向一致。但两者的**算法结构不同**（本实现是 pairwise 比较 + 互斥标志传播 + PairSet 记忆化；draft 是合并集合后递归），在深层交叉片段排布上可能产生差异——第 3.3 节 Case D 在本实现下实测合法，而按 draft 文本逐字推演（外层 `p` 的两个子选择合并后，`... on Dog` 的两对 `x` 父类型相同且参数 `true/false` 不同）可能被判冲突。这是**对外部规范文本的人工推演，没有运行任何 draft 参考实现**，因此只能作为“版本/算法差异提示”，不能作为本仓库代码的行为结论，也不构成对 graphql-core 3.2.6 的缺陷判定。

3. **不能外推到其他实现或其他版本。** `version_js = "16.8.2"` 只是版本对应标注；本报告没有逐行比对 graphql-js 上游源码，也没有运行 graphql-js、graphql-java 等实现。graphql-core 后续版本（3.3+）或上游 v17 若更新了该规则，行为可能变化（[`validate.py:42`](src/graphql/validation/validate.py#L42) 注释还提到自定义 TypeInfo 将于 v3.3 移除，侧面说明该层在演进）。

4. **本次实验矩阵的覆盖是有限的。** 第 3–6 节的实测只覆盖附录 A 列出的 schema 与查询（harness schema + 两个手写小 schema）。代码路径分析具有一般性，但“所有可能 schema/查询下均如此”不是由运行用例证明的；仓库自带 47 个用例也只覆盖其枚举的场景（例如没有专门的 `union` 成员片段 + 深层交叉参数分歧用例）。

5. **任务表述中的概念映射属于解释，不是源码原文。** 题目用“运行时类型互斥、返回类型、参数、嵌套选择兼容性”四要素概括，与代码的四个判定层次对应；但源码自身的术语是 `are_mutually_exclusive`（基于父类型种类的静态推导）、`do_types_conflict`、`same_arguments`、sub-selection conflicts。把四要素称为“运行时条件”是分析者的映射；源码层面只有静态判定。

6. **报告未覆盖该规则与其他规则/执行期的全部交互。** 例如 `@skip/@include` 对字段是否实际执行的影响、变量校验、参数 coercion、`__typename` 特殊处理等均不在本规则文件内（本规则确实对 `__typename` 无特殊分支；相关行为需查其他模块）。

---

## 11. 附录 A：复现方式与实验结果汇总

### 11.1 运行仓库自带测试

```bash
cd /srv/fb2/morning2011/0139-graphql-core-7-b26b517e
PYTHONPATH=src python3 -m pytest \
  tests/validation/test_overlapping_fields_can_be_merged.py -q -o addopts=""
# 结果：47 passed in 0.14s
# （-o addopts="" 用于绕过本环境未安装 pytest-benchmark 导致 setup.cfg 中
#   --benchmark-disable 无法识别的问题；pytest-describe 已安装，describe_* 用例正常收集）
```

### 11.2 调用规则的最小脚本模式

```python
from graphql import parse, validate
from graphql.validation.rules.overlapping_fields_can_be_merged import (
    OverlappingFieldsCanBeMergedRule as Rule,
)

schema = ...  # build_schema(...) 或 tests.validation.harness.test_schema
errors = validate(schema, parse(query), [Rule])
for e in errors:
    print(e.message, [(l.line, l.column) for l in e.locations])
```

### 11.3 本次矩阵结果汇总

| Case | 查询要点 | 单规则结果 | 关键输出 |
|---|---|---|---|
| A1 | `CatOrDog` 上 `Dog { label: name }` vs `Cat { label: nickname }`（harness） | **VALID** | — |
| A1b | 同结构，手写 `union Pet = Dog | Cat` schema | **VALID** | — |
| A2 | `Dog { label: name(surname: true) }` vs `Cat { label: name }` | **VALID** | — |
| A3 | `Dog { v: barkVolume:Int }` vs `Cat { v: furColor:FurColor }` | 1 error | `conflicting types 'Int' and 'FurColor'`，locs `(8,27),(9,27)` |
| A4 | `Dog { k: child { v:Int } }` vs `Cat { k: child { v:String } }` | 1 error | `Fields 'k' ... subfields 'v' ... 'Int' and 'String'`，locs `(8,27),(8,38),(9,27),(9,38)` |
| A5 | `Dog { k: friend { id } }` vs `Cat { k: friend { id } }`（不同复合返回类型，同形状） | **VALID** | — |
| A6 | 内联 `... on Dog/Cat { k: name/nickname }`（harness） | **VALID** | — |
| B1 | `fragment on Pet { label: name(surname:true) }` vs `on Dog { label: nickname }` | 1 error | `'name' and 'nickname' are different fields`，locs `(8,27),(9,27)` |
| B2 | 两个 `on Dog` 片段 `label: name` / `label: nickname` | 1 error | 同上，locs `(8,24),(9,24)` |
| B3 | 内联 Dog/Cat 的 `scalar: barkVolume(Int)` / `scalar: furColor(enum)`，**全规则** | 1 overlap error（无其他） | `'Int' and 'FurColor'`，locs `(4,18),(5,18)` |
| C2 | 两个 `on Pet` 片段 `name(surname:true/false)` | 1 error | `they have differing arguments`，locs `(3,22),(4,22)` |
| C3a | 参数 `$a` vs `$b` | 1 error | `differing arguments` |
| C3b | 两侧同为 `$a` | **VALID** | — |
| C4 | 互斥成员上 `@include(if:true/false)` | **VALID** | 指令不参与本规则 |
| C5 | A1+A2 组合，**全默认规则** | **VALID (0 errors)** | — |
| C6 | `Dog { k: mother {name} }` vs `Cat { k: nickname }` | 1 error | `conflicting types 'Dog' and 'String'`，locs `(3,27),(4,27)` |
| D-name | 外层 A/B 互斥、深层同 Dog 父类型字段目标互换 | 单规则 **VALID**；全量仅报我手写 schema 中 Cat 缺 `nickname` 的 FieldsOnCorrectType | 传播边界（见 3.3） |
| D-args | 外层 A/B 互斥、深层同 Dog 父类型参数 true/false | 单规则 **VALID**；**全量 0 errors** | 同上 |
| E1 | `fragment on CatOrDog { label: someFieldA/B }`（union 直接字段） | 1 overlap error；全量 +2 条 FieldsOnCorrectType | 名称冲突仍报；类型检查因 def=None 跳过 |

### 11.4 关键源码索引

| 行号 | 内容 |
|---|---|
| [`overlapping_fields_can_be_merged.py:69-86`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L69-L86) | 规则入口与错误上报（节点 `fields1 + fields2`） |
| [`:103-153`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L103-L153) | A–J 算法注释 |
| [`:156-214`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L156-L214) | 每个选择集的冲突收集（within + 片段 B/C） |
| [`:437-467`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L437-L467) | within 两两比较（互斥硬编码 False） |
| [`:470-506`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L470-L506) | 两个 field_map 按响应名交叉比较 |
| [`:509-582`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L509-L582) | **`find_conflict`：互斥公式、名称/参数/类型/嵌套判定顺序** |
| [`:585-612`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L585-L612) | `same_arguments` 与 AST 规范化 |
| [`:615-644`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L615-L644) | `do_types_conflict` |
| [`:647-728`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L647-L728) | field_map 收集、父类型记录、内联片段展开 |
| [`:731-745`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L731-L745) | 嵌套冲突折叠与节点链 |
| [`:748-784`](src/graphql/validation/rules/overlapping_fields_can_be_merged.py#L748-L784) | `PairSet` 记忆化 |
| [`tests/validation/harness.py:16-120`](tests/validation/harness.py#L16-L120) | 默认 schema（`union CatOrDog = Cat | Dog` 在第 59 行） |
| [`tests/validation/test_overlapping_fields_can_be_merged.py`](tests/validation/test_overlapping_fields_can_be_merged.py) | 47 个行为用例；union/Pet/Dog/Cat 相关见 `107-230`、`578-1039` 行 |

---

*本报告仅基于上述仓库源码、仓库测试与本次可复现实验；第 10.2 节明确列出了源码不能支撑的部分（运行时语义、最新 spec draft 差异、其他实现/版本、实验覆盖局限等）。*
