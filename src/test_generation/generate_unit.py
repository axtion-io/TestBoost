"""
Generate adaptive unit tests tool.

Generates unit tests adapted to project conventions and class type,
using LLM to create intelligent test cases.
"""

import json
import re
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path
from typing import Any

from src.java.parsing_utils import (
    _analyze_jpa_fields,
    _extract_balanced_parens,
    _is_primitive_type,
    _parse_parameters,
)
from src.java.pom import pom_child, pom_findall, pom_text
from src.lib.llm import get_llm
from src.lib.logging import get_logger
from src.lib.prompt_utils import (
    count_tests,
    extract_code_block,
    load_prompt_template,
    render_template,
    response_text,
)

logger = get_logger(__name__)


def build_generation_context(
    project_path: str,
    source_file: str,
    class_type: str | None = None,
    conventions: dict[str, Any] | None = None,
    test_requirements: list[dict[str, Any]] | None = None,
    class_index: dict[str, dict[str, Any]] | None = None,
    test_examples: list[dict[str, str]] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Read and analyze a source file into the test generation context.

    Returns (context, source_code), or (None, error message) when the source
    cannot be read. Shared by the LLM generation and the agent mode
    (`testboost context`), so both see exactly the same context.
    """
    source_path = Path(source_file)
    if not source_path.exists():
        source_path = Path(project_path) / source_file
        if not source_path.exists():
            return None, f"Source file not found: {source_file}"
    try:
        source_code = source_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return None, f"Failed to read source file: {e}"

    class_info = _analyze_class(source_code)
    context = {
        "class_name": class_info["class_name"],
        "package": class_info["package"],
        "class_type": class_type or _detect_class_type(source_code, class_info),
        "methods": class_info["methods"],
        "dependencies": class_info["dependencies"],
        "annotations": class_info["annotations"],
        "conventions": conventions or {},
        "test_requirements": test_requirements or [],
        "imports": class_info.get("imports", []),
        "is_record": class_info.get("is_record", False),
        "source_code": source_code,
        "project_path": project_path,
        "class_index": class_index,
        "test_examples": test_examples,
    }
    return context, source_code


async def generate_adaptive_tests(
    project_path: str,
    source_file: str,
    class_type: str | None = None,
    conventions: dict[str, Any] | None = None,
    test_requirements: list[dict[str, Any]] | None = None,
    class_index: dict[str, dict[str, Any]] | None = None,
    test_examples: list[dict[str, str]] | None = None,
    prompt_template_dir: str | None = None,
) -> str:
    """
    Generate unit tests adapted to project conventions.

    Args:
        project_path: Path to the Java project root directory
        source_file: Path to the source file to generate tests for
        class_type: Classification of the class (controller, service, etc.)
        conventions: Test conventions to follow
        test_requirements: Scenarios the tests must cover (edge cases, answers)
        class_index: Project class index built by `analyze` (dependency types)
        test_examples: Existing project tests used as style references
        prompt_template_dir: The technology plugin's prompt directory

    Returns:
        JSON string: success, test_code, class_type and context
        (class_name, package). Where the test is written is the plugin's call.
    """
    context, source_or_error = build_generation_context(
        project_path, source_file, class_type, conventions, test_requirements, class_index, test_examples,
    )
    if context is None:
        return json.dumps({"success": False, "error": source_or_error})

    logger.info("generating_tests_with_llm", class_name=context["class_name"])
    test_code = await _generate_test_code_with_llm(
        context, source_or_error, prompt_template_dir=prompt_template_dir,
    )

    return json.dumps({
        "success": True,
        "class_type": context["class_type"],
        "test_code": test_code,
        "context": {"class_name": context["class_name"], "package": context["package"]},
    })


_KEY_DEPENDENCIES = (
    "lombok", "junit", "mockito", "spring-boot-starter-test",
    "spring-boot-starter-data-jpa", "spring-boot-starter-web", "h2",
)

# spring-boot-starter-test bundles JUnit 5, Mockito, AssertJ and Hamcrest.
_SPRING_BOOT_STARTER_TEST_FLAGS = ("has_mockito", "has_assertj", "has_hamcrest", "has_spring_test")


@lru_cache(maxsize=16)
def _extract_project_context(project_path: str) -> str:
    """Extract key project info from pom.xml for LLM context (cached per project).

    Args:
        project_path: Root directory of the Java project

    Returns:
        Formatted string with project context, or empty string if unavailable
    """

    pom_file = Path(project_path) / "pom.xml"
    if not pom_file.exists():
        return ""

    try:
        root = ET.parse(pom_file).getroot()
        parts = ["## Project Technical Context\n"]

        # Java version
        props = pom_child(root, "properties")
        java_version = (
            pom_text(props, "java.version")
            or pom_text(props, "maven.compiler.release")
            or pom_text(props, "maven.compiler.source")
        )
        if java_version:
            parts.append(f"- **Java version**: {java_version}")

        # Spring Boot version from parent
        parent = pom_child(root, "parent")
        if "spring-boot" in (pom_text(parent, "artifactId") or ""):
            parts.append(f"- **Spring Boot version**: {pom_text(parent, 'version') or 'unknown'}")

        # Key dependencies
        key_deps = [
            f"  - {pom_text(dep, 'artifactId')} ({pom_text(dep, 'version') or 'managed'})"
            for dep in pom_findall(root, "dependency")
            if any(k in (pom_text(dep, "artifactId") or "") for k in _KEY_DEPENDENCIES)
        ]

        if key_deps:
            parts.append("- **Key dependencies**:")
            parts.extend(key_deps)

        parts.append("")
        return "\n".join(parts)

    except Exception as e:
        logger.debug("project_context_extraction_error", error=str(e))
        return ""


@lru_cache(maxsize=16)
def _detect_test_dependencies(project_path: str) -> dict[str, Any]:
    """Detect available test framework and libraries from pom.xml.

    Returns dict with framework ('junit4' or 'junit5'), available libraries,
    and flags for mockito, assertj, hamcrest.
    """
    result: dict[str, Any] = {
        "framework": "junit5",
        "has_mockito": False,
        "has_assertj": False,
        "has_hamcrest": False,
        "has_spring_test": False,
        "available_deps": [],
    }

    pom_file = Path(project_path) / "pom.xml"
    if not pom_file.exists():
        return result

    try:
        root = ET.parse(pom_file).getroot()
        has_junit4 = False
        has_junit5 = False

        for dep in pom_findall(root, "dependency"):
            aid = pom_text(dep, "artifactId")
            if not aid:
                continue
            if aid in ("junit", "junit-dep"):
                has_junit4 = True
            elif aid in ("junit-jupiter", "junit-jupiter-api", "junit-jupiter-engine"):
                has_junit5 = True
            elif aid == "spring-boot-starter-test":
                # Spring Boot 2.2+ bundles JUnit 5; explicit junit dep overrides
                has_junit5 = True
                for flag in _SPRING_BOOT_STARTER_TEST_FLAGS:
                    result[flag] = True
            elif "mockito" in aid:
                result["has_mockito"] = True
            elif aid == "assertj-core":
                result["has_assertj"] = True
            elif "hamcrest" in aid:
                result["has_hamcrest"] = True
            else:
                continue
            result["available_deps"].append(aid)

        # JUnit 5 wins when both are present
        if has_junit5:
            result["framework"] = "junit5"
        elif has_junit4:
            result["framework"] = "junit4"

        return result

    except Exception as e:
        logger.debug("test_dependency_detection_error", error=str(e))
        return result


def _build_framework_instructions(test_deps: dict[str, Any]) -> str:
    """Build framework-specific instructions for the LLM prompt."""
    fw = test_deps["framework"]
    has_mockito = test_deps["has_mockito"]
    has_assertj = test_deps["has_assertj"]

    parts: list[str] = []

    if fw == "junit4":
        parts.append("## Test Framework: JUnit 4")
        parts.append("CRITICAL: This project uses **JUnit 4**, NOT JUnit 5.")
        parts.append("- Import `org.junit.Test` (NOT `org.junit.jupiter.api.Test`)")
        parts.append("- Use `@Before` / `@After` (NOT `@BeforeEach` / `@AfterEach`)")
        parts.append("- Do NOT use `@DisplayName` (JUnit 5 only)")
        parts.append("- Do NOT use `@ExtendWith` (JUnit 5 only)")
        parts.append("- Do NOT use `@Nested` (JUnit 5 only)")
    else:
        parts.append("## Test Framework: JUnit 5")
        parts.append("- Import `org.junit.jupiter.api.Test`")
        parts.append("- Use `@BeforeEach` / `@AfterEach`")
        parts.append("- Use `@DisplayName` for readable test descriptions")

    # Mockito (shared rules, framework-specific runner)
    if has_mockito:
        runner = (
            "- Use `@RunWith(MockitoJUnitRunner.class)` on the test class"
            if fw == "junit4"
            else "- Use `@ExtendWith(MockitoExtension.class)` on the test class"
        )
        parts.append(runner)
        parts.append("- Use `@Mock` and `@InjectMocks` annotations")
        parts.append("")
        parts.append("### Mockito Rules (compilation fails if violated):")
        parts.append(
            "- `void` methods: use `doNothing().when(mock).method()` "
            "-- NEVER `when(mock.method()).thenReturn(null)`"
        )
        parts.append(
            "- `void` methods that should throw: "
            "use `doThrow(new XxxException()).when(mock).method()`"
        )
        parts.append(
            "- Mock arg matchers: use `any(ExactClass.class)` "
            "-- NOT `anyString()` for non-String params"
        )
    else:
        parts.append("- Mockito is NOT available -- do NOT import or use Mockito")
        if fw == "junit4":
            parts.append("- Create test instances manually, use real or stub implementations")
        else:
            parts.append("- Create test instances manually")

    # Assertion library
    if has_assertj:
        parts.append("- Use AssertJ: `assertThat(x).isEqualTo(y)`")
    elif fw == "junit4":
        parts.append("- Use JUnit 4 assertions: `Assert.assertEquals()`, `Assert.assertTrue()`")
        parts.append("- Import from `org.junit.Assert`")
    else:
        parts.append("- Use JUnit 5 assertions: `Assertions.assertEquals()`, etc.")

    deps = test_deps.get("available_deps", [])
    if deps:
        parts.append(f"\n**Available test dependencies**: {', '.join(deps)}")
        parts.append(
            "CRITICAL: Only use libraries listed above. Do NOT import unavailable libraries."
        )

    return "\n".join(parts) + "\n"


def _validate_generated_imports(test_code: str, test_deps: dict[str, Any]) -> list[str]:
    """Check that generated test imports match available dependencies."""
    warnings: list[str] = []
    fw = test_deps["framework"]

    if fw == "junit4":
        if "org.junit.jupiter" in test_code:
            warnings.append("Uses JUnit 5 imports but project has JUnit 4")
        if "@ExtendWith" in test_code:
            warnings.append("Uses @ExtendWith (JUnit 5) but project has JUnit 4")
        if "@BeforeEach" in test_code:
            warnings.append("Uses @BeforeEach (JUnit 5) but project has JUnit 4")
        if "@DisplayName" in test_code:
            warnings.append("Uses @DisplayName (JUnit 5) but project has JUnit 4")

    if not test_deps["has_mockito"]:
        if "org.mockito" in test_code:
            warnings.append("Uses Mockito but it is not in pom.xml")

    if not test_deps["has_assertj"]:
        if "org.assertj" in test_code:
            warnings.append("Uses AssertJ but it is not in pom.xml")

    return warnings


def _resolve_dependency_signatures_from_index(
    dependencies: list[dict[str, Any]], class_index: dict[str, dict[str, Any]]
) -> str:
    """Resolve dependency method signatures from the pre-built class index.

    Provides precise context: field types (fixes BigDecimal vs Double problems),
    inheritance chain, and all public method signatures — without filesystem I/O.
    """
    results = []
    for dep in dependencies:
        dep_type = dep.get("type", "").split("<")[0].strip()
        if not dep_type or _is_primitive_type(dep_type):
            continue
        entry = class_index.get(dep_type)
        if not entry:
            continue

        lines = [f"**{dep_type}** (field: `{dep.get('name', dep_type)}`)"]

        if entry.get("extends"):
            lines.append(f"  extends: {entry['extends']}")
        if entry.get("implements"):
            lines.append(f"  implements: {', '.join(entry['implements'])}")

        # Field types — critical for correct mock values (BigDecimal vs Double, etc.)
        fields = entry.get("fields", [])
        if fields:
            lines.append("  Fields:")
            for f in fields[:10]:
                ann_str = f" [{', '.join(f.get('annotations', []))}]" if f.get("annotations") else ""
                lines.append(f"    - `{f['type']} {f['name']}`{ann_str}")

        sigs = entry.get("public_signatures", "")
        if sigs:
            lines.append("  Methods:")
            lines.append(sigs)

        results.append("\n".join(lines))

    return "\n\n".join(results)


MAX_PROMPT_EXAMPLES = 2
# The head of a test file (imports, fixtures, first tests) carries the style.
MAX_EXAMPLE_LINES = 80


def _select_test_examples(test_examples: list[dict[str, str]], package: str) -> list[dict[str, str]]:
    """The examples closest to the class under test: same package first, then the others
    (in `analyze` order), at most MAX_PROMPT_EXAMPLES — style is shown, not repeated."""
    package_dir = "/" + package.replace(".", "/") + "/" if package else None

    def same_package(example: dict[str, str]) -> bool:
        path = "/" + example.get("path", "").replace("\\", "/")
        return bool(package_dir) and package_dir in path and "/" not in path.split(package_dir, 1)[1]

    ranked = sorted(test_examples, key=lambda e: not same_package(e))   # stable: keeps analyze order
    return ranked[:MAX_PROMPT_EXAMPLES]


def _build_specific_rules(context: dict[str, Any], source_code: str, test_deps: dict[str, Any]) -> str:
    """Rules that only apply to some classes, so that the prompt carries no irrelevant advice."""
    rules: list[str] = []
    if test_deps.get("has_mockito"):
        rules.append("    - If using Mockito: verify() for interaction count, ArgumentCaptor for argument values")
    sections = "\n".join(rules) + ("\n" if rules else "")
    if re.search(r"\b(?:Mono|Flux)<", source_code):
        sections += "\n## Reactive Types:\n- For Mono/Flux, use StepVerifier (reactor-test)\n"
    jpa = context.get("is_jpa_entity") or context["class_type"] in ("model", "repository") or any(
        a in ("Entity", "Table") for a in context.get("annotations", []))
    if jpa:
        sections += (
            "\n## JPA Entity Guidelines (CRITICAL):\n"
            "- NEVER call setId() on @GeneratedValue fields - use ReflectionTestUtils.setField(entity, \"id\", 1L)\n"
            "- Use Optional.of(entity) for present values, Optional.empty() for not-found scenarios\n"
            "- Use correct ID types (Long for JPA, not Integer)\n"
            "- Check actual date field type before using date values\n"
        )
    return sections


_EXTENDS = re.compile(r"\bclass\s+\w+(?:<[^>{]*>)?\s+extends\s+\w")

REFLECTION_SECTION = (
    "## Additional Java/Reflection Rules:\n"
    "- Private parent fields: CANNOT be accessed in anonymous subclasses — use ReflectionTestUtils.setField() "
    "or restructure\n"
    "- Reflection: always call `field.setAccessible(true)` before `.get()` / `.getInt()` — declare "
    "`throws Exception` on test method\n\n"
)


def _build_test_examples_section(test_examples: list[dict[str, str]]) -> str:
    """Build the test style examples section (examples extracted by `analyze`)."""
    if not test_examples:
        return ""
    parts = ["\n## Existing Test Examples (follow this style and imports exactly):\n"]
    for example in test_examples[:3]:
        path = example.get("path", "unknown")
        lines = example.get("content", "").splitlines()
        content = "\n".join(lines[:MAX_EXAMPLE_LINES])
        if len(lines) > MAX_EXAMPLE_LINES:
            content += f"\n// … ({len(lines) - MAX_EXAMPLE_LINES} more lines)"
        parts.append(f"### Example from `{path}`:\n```java\n{content}\n```\n")
    return "\n".join(parts)


def _extract_token_usage(response: object) -> dict[str, int | None]:
    """Extract token usage from a LangChain response (AIMessage)."""
    usage: dict[str, int | None] = {
        "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
    }
    # Try response_metadata (Anthropic, OpenAI)
    meta = getattr(response, "response_metadata", None) or {}
    tu = meta.get("token_usage") or meta.get("usage") or {}
    if tu:
        usage["prompt_tokens"] = tu.get("prompt_tokens") or tu.get("input_tokens")
        usage["completion_tokens"] = tu.get("completion_tokens") or tu.get("output_tokens")
        usage["total_tokens"] = tu.get("total_tokens")
    # Try usage_metadata (Google GenAI / newer LangChain)
    um = getattr(response, "usage_metadata", None)
    if um and not usage["total_tokens"]:
        usage["prompt_tokens"] = getattr(um, "input_tokens", None)
        usage["completion_tokens"] = getattr(um, "output_tokens", None)
        usage["total_tokens"] = getattr(um, "total_tokens", None)
    return usage


async def fix_compilation_errors(
    test_code: str,
    compile_errors: str,
    class_name: str,
    prompt_template_dir: str | None = None,
) -> str:
    """Fix compilation errors in generated test code using LLM."""
    llm = get_llm()
    _template_path = f"{prompt_template_dir}/compilation_fix.md" if prompt_template_dir else "testing/compilation_fix.md"
    template = load_prompt_template(_template_path)
    prompt = render_template(template, compile_errors=compile_errors, test_code=test_code)

    logger.debug(
        "llm_fix_prompt",
        class_name=class_name,
        prompt_length=len(prompt),
        error_lines=compile_errors.count("\n") + 1,
    )

    response = await llm.ainvoke(prompt)
    raw = response_text(response)

    usage = _extract_token_usage(response)
    logger.debug(
        "llm_fix_response",
        class_name=class_name,
        response_length=len(raw),
        **usage,
    )

    return extract_code_block(raw)


async def fix_test_runtime_errors(test_code: str, test_errors: str, class_name: str) -> str:
    """Fix runtime test failures in generated test code using LLM.

    Runs after the test compiles but `mvn test` reports failures/errors. The LLM
    sees the stack traces and the current test code, and returns a corrected
    version. The class under test is never modified.
    """
    llm = get_llm()
    template = load_prompt_template("testing/test_runtime_fix.md")
    prompt = render_template(template, test_errors=test_errors, test_code=test_code)

    logger.debug(
        "llm_runtime_fix_prompt",
        class_name=class_name,
        prompt_length=len(prompt),
        error_lines=test_errors.count("\n") + 1,
    )

    response = await llm.ainvoke(prompt)
    raw = response_text(response)

    usage = _extract_token_usage(response)
    logger.debug(
        "llm_runtime_fix_response",
        class_name=class_name,
        response_length=len(raw),
        **usage,
    )

    return extract_code_block(raw)


def build_generation_prompt(
    context: dict[str, Any], source_code: str, *, prompt_template_dir: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Render the unit-test generation prompt for a context.

    Returns (prompt, test_deps). No LLM call: this is the prompt TestBoost
    sends to its own LLM, and the one `testboost context` hands to a host
    agent (Claude Code, OpenCode…) in agent mode.
    """
    class_name = context["class_name"]
    package = context["package"]
    class_type = context["class_type"]
    methods = context["methods"]
    dependencies = context["dependencies"]
    test_requirements = context.get("test_requirements", [])
    conventions = context.get("conventions", {})
    project_path = context.get("project_path", "")
    class_index: dict[str, dict[str, Any]] | None = context.get("class_index")
    test_examples: list[dict[str, str]] | None = context.get("test_examples")

    # Extract project context from pom.xml
    project_context = _extract_project_context(project_path) if project_path else ""

    # Detect test framework and available dependencies
    test_deps = _detect_test_dependencies(project_path) if project_path else {
        "framework": "junit5", "has_mockito": True, "has_assertj": True,
        "has_hamcrest": False, "has_spring_test": False, "available_deps": [],
    }
    framework_instructions = _build_framework_instructions(test_deps)

    # Context built once by `analyze` (.testboost/analysis.md)
    existing_test_example = _build_test_examples_section(_select_test_examples(test_examples or [], package))
    dep_signatures = (
        _resolve_dependency_signatures_from_index(dependencies, class_index)
        if class_index else ""
    )
    dep_section = ""
    if dep_signatures:
        dep_section = (
            "\n## Dependency Method Signatures "
            "(use EXACT parameter types in any() matchers and doThrow/doNothing calls):\n"
            + dep_signatures + "\n"
        )

    # Inheritance context: if the class extends a parent in the index, provide parent details.
    inheritance_context = ""
    if class_index:
        class_entry = class_index.get(class_name, {})
        parent_name = class_entry.get("extends")
        if parent_name:
            parent_entry = class_index.get(parent_name, {})
            if parent_entry:
                parent_sigs = parent_entry.get("public_signatures", "")
                parent_fields = parent_entry.get("fields", [])
                field_lines = "\n".join(
                    f"  - `{f['type']} {f['name']}`" for f in parent_fields[:10]
                )
                inheritance_context = (
                    f"\n## Parent Class `{parent_name}` (inherited by `{class_name}`):\n"
                    + (f"Fields:\n{field_lines}\n" if field_lines else "")
                    + (f"Methods:\n{parent_sigs}\n" if parent_sigs else "")
                )

    # Build conventions section for the prompt
    conventions_section = ""
    if conventions:
        naming = conventions.get("naming", {})
        assertions = conventions.get("assertions", {})
        mocking = conventions.get("mocking", {})
        setup = conventions.get("setup_patterns", {})
        conventions_section = f"""
## Project Test Conventions (MUST follow):
- **Naming pattern**: {naming.get('dominant_pattern', 'descriptive')}
- **Case style**: {'snake_case' if naming.get('uses_snake_case') else 'camelCase'}
- **Assertion style**: {assertions.get('dominant_style', 'assertj')} (use this, not others)
- **Uses Mockito**: {'yes - use @Mock and @InjectMocks' if mocking.get('uses_mockito', True) else 'no'}
- **Uses @MockBean**: {'yes - for Spring integration' if mocking.get('uses_spring_mock_bean') else ('no - use @Mock' if mocking.get('uses_mockito', True) else 'no')}
- **Uses @Nested classes**: {'yes' if setup.get('uses_nested') else 'no'}
- **Uses @ParameterizedTest**: {'yes - prefer parameterized tests for similar scenarios' if setup.get('uses_parameterized') else 'no'}
"""

    # Build class-type-specific instructions (framework-aware)
    fw = test_deps["framework"]
    mockito_runner = (
        "@RunWith(MockitoJUnitRunner.class)" if fw == "junit4"
        else "@ExtendWith(MockitoExtension.class)"
    )
    spring_runner = (
        "@RunWith(SpringRunner.class)\n- Use " if fw == "junit4"
        else ""
    )

    class_type_instructions = ""
    if class_type == "controller":
        class_type_instructions = f"""
## Controller-Specific Instructions:
- Use {spring_runner}@WebMvcTest({class_name}.class) for test class annotation
- Use @MockBean for service dependencies (NOT @Mock)
- Use MockMvc for HTTP request testing
- Test HTTP status codes, response body, and content type
- Skip null parameter tests (Spring @Valid handles validation)
"""
    elif class_type == "service":
        class_type_instructions = f"""
## Service-Specific Instructions:
- Use {mockito_runner}
- Use @Mock for repository and other dependencies
- Use @InjectMocks for the service under test
- Verify mock interactions with verify()
- Test business logic, validation, and exception scenarios
"""
    elif class_type == "repository":
        class_type_instructions = f"""
## Repository-Specific Instructions:
- Use {spring_runner}@DataJpaTest for repository testing
- Use TestEntityManager for test data setup
- Test custom query methods
- Verify data persistence and retrieval
"""

    # Build prompt from template
    methods_json = "".join(
        f"\n  - `{m['name']}({m.get('parameters', '')})` → `{m.get('return_type', 'void')}`" for m in methods
    ) or " none"
    test_requirements_section = (
        json.dumps(test_requirements, indent=2) if test_requirements
        else "Generate standard coverage tests for all public methods."
    )

    _template_path = f"{prompt_template_dir}/unit_test_generation.md" if prompt_template_dir else "testing/unit_test_generation.md"
    template = load_prompt_template(_template_path)
    prompt = render_template(
        template,
        project_context=project_context,
        framework_instructions=framework_instructions,
        conventions_section=conventions_section,
        class_type_instructions=class_type_instructions,
        dep_section=dep_section,
        inheritance_context=inheritance_context,
        existing_test_example=existing_test_example,
        source_code=source_code,
        class_name=class_name,
        package=package,
        class_type=class_type,
        dependencies_json=json.dumps(dependencies, indent=2),
        methods_json=methods_json,
        test_requirements_section=test_requirements_section,
        # Reflection advice only matters for a subclass (private parent fields).
        reflection_section=REFLECTION_SECTION if _EXTENDS.search(source_code) else "",
        specific_rules=_build_specific_rules(context, source_code, test_deps),
    )
    return prompt, test_deps


async def _generate_test_code_with_llm(context: dict[str, Any], source_code: str, *, prompt_template_dir: str | None = None) -> str:
    """
    Generate test code using LLM for intelligent, context-aware tests.

    Args:
        context: Test generation context with class info, methods, dependencies
        source_code: The original Java source code

    Returns:
        Generated test code as string
    """
    llm = get_llm()
    prompt, test_deps = build_generation_prompt(context, source_code, prompt_template_dir=prompt_template_dir)
    class_name = context["class_name"]
    class_type = context["class_type"]

    try:
        # Call LLM to generate tests
        logger.debug(
            "llm_generate_prompt",
            class_name=class_name,
            prompt_length=len(prompt),
            class_type=class_type,
        )

        response = await llm.ainvoke(prompt)

        # Extract the test code from response
        test_code = response_text(response)

        usage = _extract_token_usage(response)
        logger.debug(
            "llm_generate_response",
            class_name=class_name,
            response_length=len(test_code),
            **usage,
        )

        test_code = extract_code_block(test_code)

        # Validate that we got actual test code (technology-aware)
        if count_tests(test_code) == 0:
            logger.warning(
                "llm_generated_invalid_test",
                class_name=class_name,
                response_preview=test_code[:200],
            )
            raise ValueError(
                f"LLM generated invalid test code for {class_name}: "
                "output does not contain @Test annotation, class declaration, or def test_ functions"
            )

        # Validate imports match available dependencies
        import_warnings = _validate_generated_imports(test_code, test_deps)
        if import_warnings:
            logger.warning(
                "generated_test_import_mismatch",
                class_name=class_name,
                warnings=import_warnings,
            )

        logger.info(
            "llm_test_generation_success",
            class_name=class_name,
            test_count=count_tests(test_code),
        )
        return test_code

    except Exception as e:
        logger.error(
            "llm_test_generation_failed",
            class_name=class_name,
            error=str(e),
        )
        # CRITICAL: Do NOT silently fall back to templates.
        # If the LLM is unreachable, the error must propagate immediately.
        raise


_TYPE_DECLARATION = re.compile(r"\b(class|record|interface|enum)\s+(\w+)")
_COMMENTS = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)


def _strip_comments(source_code: str) -> str:
    """Java source without comments ('// this class …' must not read as a declaration)."""
    return _COMMENTS.sub(lambda m: "\n" * m.group(0).count("\n"), source_code)


def _analyze_class(source_code: str) -> dict[str, Any]:
    """Analyze Java class structure."""
    methods: list[dict[str, Any]] = []
    dependencies: list[dict[str, str]] = []
    annotations: list[str] = []
    fields: list[str] = []
    imports: list[str] = []

    info: dict[str, Any] = {
        "class_name": "",
        "package": "",
        "methods": methods,
        "dependencies": dependencies,
        "annotations": annotations,
        "fields": fields,
        "imports": imports,
        "is_record": False,
    }

    # Extract package
    package_match = re.search(r"package\s+([\w.]+);", source_code)
    if package_match:
        info["package"] = package_match.group(1)

    # Extract imports
    import_pattern = re.compile(r"import\s+([\w.]+(?:\.\*)?);", re.MULTILINE)
    for match in import_pattern.finditer(source_code):
        imports.append(match.group(1))

    # The file's type is its FIRST type declaration: nested records/classes come later
    # (e.g. `public final class Vaud { public record Ferie(...) {} … }` is Vaud, a class).
    code = _strip_comments(source_code)
    decl = _TYPE_DECLARATION.search(code)
    if not decl:
        return info
    kind, info["class_name"] = decl.group(1), decl.group(2)

    class_annotations = re.findall(r"@(\w+)(?:\([^)]{0,2000}\))?", code[:decl.start()])
    annotations.extend(a for a in class_annotations if a in (
        'Controller', 'RestController', 'Service', 'Repository', 'Component',
        'RequestMapping', 'Timed', 'Transactional', 'Configuration', 'Bean',
        'Slf4j', 'Log4j2', 'Data', 'Entity', 'Table', 'Document'
    ))

    if kind == "record":
        info["is_record"] = True
        components = _extract_balanced_parens(code, code.index("(", decl.end()))
        for param in _parse_parameters(components):
            if not _is_primitive_type(param["type"]):
                dependencies.append({"type": param["type"], "name": param["name"]})
        return info

    # Extract constructor parameters for dependency injection
    class_name = info["class_name"]
    if class_name:
        constructor_pattern = re.compile(
            rf"(?:public\s+)?{re.escape(class_name)}\s*\(([^)]{{0,2000}})\)",
            re.MULTILINE | re.DOTALL
        )
        for match in constructor_pattern.finditer(source_code):
            constructor_params = match.group(1)
            if constructor_params.strip():
                for param in _parse_parameters(constructor_params):
                    if not _is_primitive_type(param["type"]):
                        if not any(d["name"] == param["name"] for d in dependencies):
                            dependencies.append({"type": param["type"], "name": param["name"]})

    # Extract methods
    method_sig_pattern = re.compile(
        r"(public|private|protected)\s+"
        r"(?:static\s+)?(?:final\s+)?(?:synchronized\s+)?"
        r"(\w+(?:<[^>]+>)?)\s+"
        r"(\w+)\s*\(",
        re.MULTILINE,
    )

    for match in method_sig_pattern.finditer(source_code):
        visibility = match.group(1)
        return_type = match.group(2)
        method_name = match.group(3)

        if method_name == info["class_name"] or return_type in ("record", "class", "interface", "enum"):
            continue                       # constructor, or a nested type declaration

        # Filter private methods - they shouldn't be tested directly
        if visibility == "private":
            continue

        params = _extract_balanced_parens(source_code, match.end() - 1)
        parsed_params = _parse_parameters(params)

        methods.append(
            {
                "name": method_name,
                "return_type": return_type,
                "parameters": params,
                "parsed_params": parsed_params,
                "is_void": return_type == "void",
                "visibility": visibility,
            }
        )

    # Extract dependencies (fields with @Autowired, @Inject, etc.)
    dep_pattern = re.compile(
        r"@(?:Autowired|Inject|Resource)\s+(?:private\s+)?(\w+(?:<[^>]+>)?)\s+(\w+)", re.MULTILINE
    )
    for match in dep_pattern.finditer(source_code):
        dep_type = match.group(1)
        dep_name = match.group(2)
        if not any(d["name"] == dep_name for d in dependencies):
            dependencies.append({"type": dep_type, "name": dep_name})

    # Analyze JPA entity fields
    jpa_info = _analyze_jpa_fields(source_code)
    info["jpa_info"] = jpa_info
    info["is_jpa_entity"] = "Entity" in annotations or "Table" in annotations

    return info


def _detect_class_type(source_code: str, class_info: dict[str, Any]) -> str:
    """Auto-detect class type from code patterns."""
    class_name = class_info["class_name"].lower()
    annotations = [a.lower() for a in class_info["annotations"]]

    if "controller" in class_name or "restcontroller" in annotations or "controller" in annotations:
        return "controller"
    elif "service" in class_name or "service" in annotations:
        return "service"
    elif "repository" in class_name or "repository" in annotations:
        return "repository"
    elif "entity" in annotations or "table" in annotations:
        return "model"
    else:
        return "utility"


async def analyze_edge_cases(source_code: str, class_name: str, class_type: str) -> list[dict[str, Any]]:
    """Analyze a Java class for edge case test scenarios using the edge_case_analysis prompt.

    Returns a list of edge case scenarios as dicts with method, scenario, description,
    input_hint, expected_behavior, and category fields.
    """
    template = load_prompt_template("testing/edge_case_analysis.md")
    prompt = render_template(
        template,
        source_code=source_code,
        class_name=class_name,
        class_type=class_type,
    )

    llm = get_llm()
    response = await llm.ainvoke(prompt)
    # JSON may be wrapped in markdown fences
    text = extract_code_block(response_text(response))

    try:
        scenarios = json.loads(text)
        if isinstance(scenarios, list):
            logger.info("edge_case_analysis_success", class_name=class_name, scenarios=len(scenarios))
            return scenarios
    except json.JSONDecodeError:
        logger.warning("edge_case_analysis_parse_error", class_name=class_name)

    return []


def build_agent_brief(
    context: dict[str, Any],
    source_file: str,
    test_path: str,
    *,
    technology: str = "java-spring",
    coverage: dict[str, Any] | None = None,
) -> str:
    """Short brief for a host agent (agent mode): what only TestBoost knows, not the whole prompt.

    The agent reads the source itself; the brief gives where to write, the test stack actually
    available, the detected conventions, the exact signatures of the dependencies (class index),
    the parent class, what JaCoCo found uncovered, and which project tests to imitate.
    """
    class_name, package = context["class_name"], context["package"]
    project_path = context.get("project_path", "")
    class_index = context.get("class_index") or {}
    lines = [
        f"# Test to write: `{test_path}`",
        "",
        f"- **Class under test**: `{source_file}` — read it ({context['class_type']}"
        + (f", package `{package}`" if package else "") + ")",
    ]
    if coverage:
        lines.append(f"- **Current line coverage**: {coverage.get('line_pct')}%"
                     + (f"; uncovered lines: {coverage['uncovered']}" if coverage.get("uncovered") else "")
                     + (f"; lines with missed branches: {coverage['partial']}" if coverage.get("partial") else ""))

    if technology == "python-pytest":
        lines.append("- **Test stack**: pytest, `unittest.mock`")
    else:
        deps = _detect_test_dependencies(project_path) if project_path else {
            "framework": "junit5", "has_mockito": True, "has_assertj": True, "available_deps": []}
        stack = ["JUnit 4" if deps["framework"] == "junit4" else "JUnit 5"]
        stack += [name for flag, name in (("has_assertj", "AssertJ"), ("has_mockito", "Mockito"),
                                          ("has_hamcrest", "Hamcrest")) if deps.get(flag)]
        missing = [name for flag, name in (("has_assertj", "AssertJ"), ("has_mockito", "Mockito"))
                   if not deps.get(flag)]
        lines.append(f"- **Test stack available**: {', '.join(stack)}"
                     + (f" — NOT available: {', '.join(missing)}" if missing else ""))

    conventions = context.get("conventions") or {}
    if conventions.get("success", True) and conventions:
        naming = conventions.get("naming", {}).get("dominant_pattern")
        style = conventions.get("assertions", {}).get("dominant_style")
        setup = conventions.get("setup_patterns", {})
        flags = [name for key, name in (("uses_nested", "@Nested"), ("uses_parameterized", "@ParameterizedTest"))
                 if setup.get(key)]
        parts = [p for p in (f"naming `{naming}`" if naming and naming != "unknown" else "",
                             f"assertions `{style}`" if style and style != "unknown" else "",
                             f"uses {', '.join(flags)}" if flags else "") if p]
        if parts:
            lines.append(f"- **Project conventions**: {'; '.join(parts)}")

    examples = _select_test_examples(context.get("test_examples") or [], package)
    if examples:
        lines.append("- **Style to imitate**: " + ", ".join(f"`{e['path']}`" for e in examples))

    signatures = _resolve_dependency_signatures_from_index(context["dependencies"], class_index)
    if signatures:
        lines += ["", "## Dependencies (exact signatures — use these types in mocks and matchers)", "",
                  signatures]
    parent = class_index.get(class_name, {}).get("extends")
    if parent and class_index.get(parent, {}).get("public_signatures"):
        lines += ["", f"## Parent class `{parent}`", "", class_index[parent]["public_signatures"]]
    if context.get("test_requirements"):
        lines += ["", "## Scenarios to cover", "", json.dumps(context["test_requirements"], indent=2)]

    lines += [
        "",
        "## Rules",
        "",
        "- Mutation-resistant: assert exact values (both branches, boundaries at/below/above), never "
        "just non-null; derive expected values from the code or an independent source, never guess.",
        "- Only real project classes and the libraries above: no stub/shadow classes.",
        f"- Write this one file at `{test_path}`, then run `testboost generate <project> --agent`.",
    ]
    return "\n".join(lines) + "\n"
